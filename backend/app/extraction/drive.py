"""Google Drive import (spec §5c).

One-time OAuth; a manual "Scan" button (no background polling). Scans ONLY the configured
recipes folder — never a backup folder — and tracks processed file ids so re-scans skip
them. Each file becomes a draft. All Google libraries are imported lazily and the whole
path is optional: with nothing configured, `available()` is False and callers get a clear
message instead of a crash.
"""
from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import time
from pathlib import Path

from .. import config
from . import claude, media
from .draft import to_recipe_input
from .errors import ExtractionError, FeatureUnavailable
from .tags import load_tag_index

# readonly → scan the user's Recipes folder (import, §5c);
# drive.file → create/overwrite the app's own backup file (§11). One consent covers both.
FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"  # create/write files the app made (backups)
SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    FILE_SCOPE,
]


def client_configured() -> bool:
    """OAuth client secrets present — enough to connect a Google account (import or backup)."""
    return bool(config.GOOGLE_CLIENT_SECRETS)


_FOLDER_ID_KEY = "import.drive_folder_id"
_FOLDER_NAME_KEY = "import.drive_folder_name"


def _setting(key: str) -> str:
    # Local import: db imports config, and this module is imported very early.
    from ..db import get_connection

    try:
        conn = get_connection()
        try:
            row = conn.execute("SELECT value FROM app_setting WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    return (row["value"] if row else "") or ""


def import_folder_id() -> str:
    """The Drive folder to scan for recipes: the one pasted in the app, else DRIVE_FOLDER_ID from .env."""
    return _setting(_FOLDER_ID_KEY) or config.DRIVE_FOLDER_ID


def import_folder_name() -> str:
    return _setting(_FOLDER_NAME_KEY) if _setting(_FOLDER_ID_KEY) else ""


def available() -> bool:
    """Configured enough to attempt Drive IMPORT (client secrets + a target folder)."""
    return bool(config.GOOGLE_CLIENT_SECRETS and import_folder_id())


_FOLDER_LINK = re.compile(r"/folders/([A-Za-z0-9_-]{10,})")
_ID_PARAM = re.compile(r"[?&]id=([A-Za-z0-9_-]{10,})")
_BARE_ID = re.compile(r"[A-Za-z0-9_-]{10,}")


def parse_folder_id(text: str) -> str:
    """Pull a folder id out of whatever was pasted: a share link, an address-bar link, or the bare id."""
    t = (text or "").strip()
    if not t:
        raise FeatureUnavailable("Paste the link to your Drive folder.", needs="folder link")
    if "/file/d/" in t or "/document/d/" in t or "/spreadsheets/d/" in t:
        raise FeatureUnavailable(
            "That's a link to a single file. Open the folder in Google Drive and copy its link "
            "(right-click the folder → Share → Copy link).", needs="folder link")
    for rx in (_FOLDER_LINK, _ID_PARAM):
        m = rx.search(t)
        if m:
            return m.group(1)
    if _BARE_ID.fullmatch(t):
        return t
    raise FeatureUnavailable(
        "That doesn't look like a Google Drive folder link. It should look like "
        "https://drive.google.com/drive/folders/…", needs="folder link")


def set_import_folder(conn: sqlite3.Connection, link: str, service=None) -> str:
    """Check the pasted folder is real and readable with the connected Google account, remember it,
    and return its name."""
    _require_client_secrets()
    folder_id = parse_folder_id(link)
    if service is None:
        creds = _load_credentials()
        _, _, _, build, _ = _lazy_imports()
        service = build("drive", "v3", credentials=creds, cache_discovery=False)
    try:
        f = service.files().get(fileId=folder_id, fields="id,name,mimeType,trashed").execute()
    except Exception as e:
        status = getattr(getattr(e, "resp", None), "status", None)
        if status in (403, 404):
            raise FeatureUnavailable(
                "Google can't open that folder. Make sure you're connected as the Google account "
                "that owns it (or that it's shared with), then try again.", needs="folder access") from e
        raise
    if f.get("trashed") or f.get("mimeType") != "application/vnd.google-apps.folder":
        raise FeatureUnavailable("That link isn't a Drive folder (or it's in the trash).", needs="folder link")
    for key, value in ((_FOLDER_ID_KEY, f["id"]), (_FOLDER_NAME_KEY, f.get("name", ""))):
        conn.execute(
            "INSERT INTO app_setting(key, value, updated_at) VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value),
        )
    return f.get("name", "")


def clear_import_folder(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM app_setting WHERE key IN (?, ?)", (_FOLDER_ID_KEY, _FOLDER_NAME_KEY))


def _require_client_secrets() -> None:
    if not config.GOOGLE_CLIENT_SECRETS:
        raise FeatureUnavailable(
            "Connecting Google needs OAuth client secrets. Set GOOGLE_CLIENT_SECRETS to the "
            "path of your downloaded client_secret.json (a Desktop-app OAuth client).",
            needs="GOOGLE_CLIENT_SECRETS",
        )


def _require_configured() -> None:
    _require_client_secrets()
    if not import_folder_id():
        raise FeatureUnavailable(
            "Choose your Drive recipes folder on the Import page (paste its link).",
            needs="Drive folder",
        )


def _lazy_imports():
    try:
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import Flow
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaIoBaseDownload
    except ImportError as e:  # pragma: no cover
        raise FeatureUnavailable(
            "Google libraries aren't installed. Run: pip install -r requirements.txt",
            needs="google-api-python-client",
        ) from e
    return Credentials, Flow, Request, build, MediaIoBaseDownload


def _token_path() -> Path:
    return Path(config.GOOGLE_TOKEN_PATH)


def authorized() -> bool:
    return _token_path().exists()


# When Google rejects the saved sign-in ("invalid_grant" on refresh) nothing but signing in again
# fixes it: the sign-in expired, was revoked in the person's Google account, or — the classic — the
# Google Cloud app is still in "Testing", where Google expires sign-ins after 7 days. We remember
# that, so Settings can say "reconnect" instead of claiming "Connected", and so scheduled backups
# stop retrying something that can't succeed.
_RECONNECT_KEY = "google.reconnect_needed"
RECONNECT_MESSAGE = (
    "Google no longer accepts the saved sign-in (expired or revoked). In Settings → Google account: "
    "Disconnect, then Connect Google again. If it keeps expiring after about a week, publish your "
    "Google Cloud app (Audience → Publish app)."
)


def reconnect_needed() -> bool:
    from ..db import get_connection

    try:
        conn = get_connection()
        try:
            row = conn.execute("SELECT value FROM app_setting WHERE key = ?", (_RECONNECT_KEY,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return bool(row and row[0] == "1")


def _set_reconnect_needed(needed: bool) -> None:
    from ..db import get_connection

    try:
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO app_setting(key, value, updated_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (_RECONNECT_KEY, "1" if needed else "0"),
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass  # never let bookkeeping hide the real problem


def refresh_credentials(creds) -> None:
    """Refresh an expired access token, turning Google's raw refusal into something actionable."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request

    try:
        creds.refresh(Request())
    except RefreshError as e:
        if "invalid_grant" in str(e).lower():
            _set_reconnect_needed(True)
            raise FeatureUnavailable(RECONNECT_MESSAGE, needs="Google sign-in") from e
        raise FeatureUnavailable(f"Google didn't accept the saved sign-in: {str(e)[:150]}", needs="Google sign-in") from e


def _load_credentials():
    _require_configured()
    Credentials, _, Request, _, _ = _lazy_imports()
    if not _token_path().exists():
        raise FeatureUnavailable(
            "Google Drive isn't authorized yet. Open the Drive setup in the app to connect "
            "your Google account (one time).",
            needs="Drive authorization",
        )
    creds = Credentials.from_authorized_user_file(str(_token_path()), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        refresh_credentials(creds)
        _token_path().write_text(creds.to_json())
    return creds


# --------------------------------------------------------------------------- #
# OAuth (manual code exchange — works for a headless LAN device)
# --------------------------------------------------------------------------- #
def _make_flow(redirect_uri: str):
    _, Flow, _, _, _ = _lazy_imports()
    return Flow.from_client_secrets_file(
        config.GOOGLE_CLIENT_SECRETS, scopes=SCOPES, redirect_uri=redirect_uri
    )


# Modern Google OAuth libraries add PKCE to the sign-in link: the code Google sends back is only
# redeemable together with a secret ("code verifier") generated when the link was made. The link is
# built in one request and the pasted code arrives in another, so remember each verifier here
# (keyed by the link's `state`, which also appears in the address the person pastes).
_PENDING_TTL = 30 * 60
_MAX_PENDING = 5
_pending: dict[str, tuple[str | None, float]] = {}
_latest_state: str | None = None


class AuthError(Exception):
    """Connecting Google failed in a way the person can act on; the message is shown to them."""


def _remember(state: str, verifier: str | None) -> None:
    global _latest_state
    now = time.time()
    for k in [k for k, (_, t) in _pending.items() if now - t > _PENDING_TTL]:
        del _pending[k]
    while len(_pending) >= _MAX_PENDING:
        del _pending[min(_pending, key=lambda k: _pending[k][1])]
    _pending[state] = (verifier, now)
    _latest_state = state


def _recall(state: str | None) -> tuple[bool, str | None]:
    """(found, verifier) for the link this code came from; with no state, the most recent link."""
    key = state if state in _pending else _latest_state
    entry = _pending.get(key) if key else None
    if entry is None or time.time() - entry[1] > _PENDING_TTL:
        return False, None
    return True, entry[0]


def auth_url(redirect_uri: str) -> str:
    _require_client_secrets()  # connecting only needs the client; folder is for scanning
    flow = _make_flow(redirect_uri)
    url, state = flow.authorization_url(access_type="offline", prompt="consent", include_granted_scopes="true")
    _remember(state, getattr(flow, "code_verifier", None))
    return url


def _granted_scopes(flow) -> set[str]:
    scope = (getattr(flow.oauth2session, "token", None) or {}).get("scope") or []
    return set(scope.split() if isinstance(scope, str) else scope)


def finish_auth(code: str, redirect_uri: str, state: str | None = None) -> None:
    _require_client_secrets()
    found, verifier = _recall(state)
    if not found:
        raise AuthError(
            "That sign-in link has expired or the app restarted since you started. "
            "Tap Connect Google to start again, then paste the new address right away."
        )
    # Google returns only the permissions that were ticked; we check below that the one we need
    # is among them instead of letting the library fail with an unhelpful warning.
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    flow = _make_flow(redirect_uri)
    kwargs = {"code": code}
    if verifier:
        kwargs["code_verifier"] = verifier
    try:
        flow.fetch_token(**kwargs)
    except Exception as e:
        text = f"{e.__class__.__name__} {e}".lower()
        if "invalid_grant" in text:
            raise AuthError(
                "That code was already used or has expired. Tap Connect Google to start again, "
                "then paste the new address right away."
            ) from e
        raise AuthError(f"Google didn't accept the code: {str(e)[:200]}") from e

    if FILE_SCOPE not in _granted_scopes(flow):
        raise AuthError(
            "Google didn't grant permission to save files in your Drive. Start again and tick "
            "every box on the permissions screen."
        )
    if not flow.credentials.refresh_token:
        raise AuthError(
            "Google didn't give a lasting sign-in. Remove “Recipe App” at myaccount.google.com/permissions, "
            "then connect again."
        )
    _token_path().parent.mkdir(parents=True, exist_ok=True)
    _token_path().write_text(flow.credentials.to_json())
    _set_reconnect_needed(False)


def disconnect() -> bool:
    """Remove the stored Google token (revokes the app's local access)."""
    p = _token_path()
    _set_reconnect_needed(False)
    if p.exists():
        p.unlink()
        return True
    return False


# --------------------------------------------------------------------------- #
# Scan
# --------------------------------------------------------------------------- #
def _download_bytes(service, file_id: str, MediaIoBaseDownload) -> bytes:
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, service.files().get_media(fileId=file_id))
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buf.getvalue()


def _export_doc_text(service, file_id: str) -> str:
    data = service.files().export(fileId=file_id, mimeType="text/plain").execute()
    return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)


def scan(conn: sqlite3.Connection, persist) -> dict:
    """Scan the configured folder; create a draft per new file. `persist(recipe, media)`
    stores a draft and returns its id. Returns a summary dict for the UI."""
    creds = _load_credentials()
    _, _, _, build, MediaIoBaseDownload = _lazy_imports()
    service = build("drive", "v3", credentials=creds, cache_discovery=False)

    processed = {r["file_id"] for r in conn.execute("SELECT file_id FROM drive_processed")}
    tag_index = load_tag_index(conn)

    q = f"'{import_folder_id()}' in parents and trashed = false"
    resp = service.files().list(
        q=q, fields="files(id, name, mimeType)", pageSize=200
    ).execute()
    files = resp.get("files", [])

    created, skipped, errors = [], [], []
    for f in files:
        fid, name, mime = f["id"], f.get("name", "file"), f.get("mimeType", "")
        if fid in processed:
            continue
        try:
            if mime.startswith("image/"):
                if not claude.available():
                    raise FeatureUnavailable("image files need Claude vision (ANTHROPIC_API_KEY)")
                raw = _download_bytes(service, fid, MediaIoBaseDownload)
                extracted = claude.extract_from_image(raw, _vision_type(mime), tag_index.allowed_by_category)
                rel = media.save_bytes(raw, content_type=mime, filename=name)
                recipe = to_recipe_input(extracted, source_type="drive", tag_index=tag_index, hero_image=rel)
                media_rows = [{"kind": "image", "path": rel, "caption": name}]
            elif mime == "application/vnd.google-apps.document":
                if not claude.available():
                    raise FeatureUnavailable("document files need Claude (ANTHROPIC_API_KEY)")
                text = _export_doc_text(service, fid)
                extracted = claude.structure_text(text, tag_index.allowed_by_category, kind="document")
                recipe = to_recipe_input(extracted, source_type="drive", tag_index=tag_index)
                media_rows = []
            elif mime.startswith("text/"):
                if not claude.available():
                    raise FeatureUnavailable("text files need Claude (ANTHROPIC_API_KEY)")
                text = _download_bytes(service, fid, MediaIoBaseDownload).decode("utf-8", "replace")
                extracted = claude.structure_text(text, tag_index.allowed_by_category, kind="text file")
                recipe = to_recipe_input(extracted, source_type="drive", tag_index=tag_index)
                media_rows = []
            else:
                skipped.append({"name": name, "reason": f"unsupported type {mime}"})
                continue

            recipe.source_name = recipe.source_name or "Google Drive"
            recipe_id = persist(recipe, media_rows)
            conn.execute(
                "INSERT OR REPLACE INTO drive_processed(file_id, recipe_id, name, processed_at) "
                "VALUES (?, ?, ?, datetime('now'))",
                (fid, recipe_id, name),
            )
            created.append({"name": name, "recipe_id": recipe_id})
        except (ExtractionError, FeatureUnavailable) as e:
            errors.append({"name": name, "error": getattr(e, "message", str(e))})
        except Exception as e:  # keep scanning the rest of the batch
            errors.append({"name": name, "error": str(e)[:200]})

    conn.commit()
    return {"created": created, "skipped": skipped, "errors": errors, "total_seen": len(files)}


def _vision_type(mime: str) -> str:
    return mime if mime in {"image/jpeg", "image/png", "image/gif", "image/webp"} else "image/jpeg"
