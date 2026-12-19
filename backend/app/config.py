"""Configuration via environment / .env (never hardcoded — CLAUDE.md rule 4)."""
from __future__ import annotations

import os
from pathlib import Path

# Load .env if present (optional dependency-free loader).
def _load_dotenv() -> None:
    # Look for .env at the repo root (two levels up from this file: backend/app/ -> repo/).
    for candidate in (Path.cwd() / ".env", Path(__file__).resolve().parents[2] / ".env"):
        if candidate.is_file():
            for raw in candidate.read_text().splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                os.environ.setdefault(key, value)
            return


_load_dotenv()

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parents[2]

# GOLDEN RULE #1: the SQLite DB lives on LOCAL DISK ONLY — never on a NAS/NFS/SMB mount.
# Default to a local ./data/recipes.db relative to the backend package.
DB_PATH = Path(
    os.environ.get("RECIPE_DB_PATH", str(_REPO_ROOT / "backend" / "data" / "recipes.db"))
).expanduser()

# Media root: originals may live on the NAS (spec §2). Only used from Chunk C onward,
# but wired here so the path is configurable from day one. Store RELATIVE paths in the DB.
MEDIA_ROOT = Path(
    os.environ.get("MEDIA_ROOT", str(_REPO_ROOT / "backend" / "media"))
).expanduser()

# Where the built React app lives (Vite build output). Served as static files by FastAPI.
FRONTEND_DIST = Path(
    os.environ.get("FRONTEND_DIST", str(_REPO_ROOT / "frontend" / "dist"))
).expanduser()

# Home city default for Places (Chunk D). Harmless to define now.
HOME_CITY = os.environ.get("HOME_CITY", "")

# Server bind (LAN-only, plain HTTP — CLAUDE.md rule 9).
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))

# ---------------------------------------------------------------------------
# Chunk B — imports. Every credential is optional: a missing one disables ONLY
# its feature, with a clear message (CLAUDE.md rule 8; chunk-B prompt). Nothing
# here is required for the manual app to run.
# ---------------------------------------------------------------------------
# Anthropic (Claude) — screenshot/vision, text structuring, tagging, equipment inference.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
# Default workhorse + fallback for messy/low-confidence extractions (spec §10).
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001").strip()
ANTHROPIC_FALLBACK_MODEL = os.environ.get("ANTHROPIC_FALLBACK_MODEL", "claude-sonnet-5").strip()
# Most Claude can write back in one reply. A long recipe as JSON (many ingredients, notes, tags)
# runs well past 2,000 tokens; a cap that's too low cuts the JSON off mid-way and the import fails with
# "Claude did not return valid recipe JSON". You're only billed for tokens actually written.
ANTHROPIC_MAX_TOKENS = int(os.environ.get("ANTHROPIC_MAX_TOKENS", "8192"))
# Largest PDF accepted for import. (Claude itself takes about 32 MB / 100 pages per request.)
PDF_MAX_MB = int(os.environ.get("PDF_MAX_MB", "20"))
# Recipe generation (Chunk F, spec §18) is a reasoning task — use a stronger model than the
# Haiku extraction default. Sonnet by default; configurable (escalate to Opus if you like).
ANTHROPIC_BUILDER_MODEL = os.environ.get("ANTHROPIC_BUILDER_MODEL", "claude-sonnet-5").strip()
# Video import combines many frames + a narration transcript into one recipe — a richer,
# multimodal task than a single screenshot, so it defaults to the stronger model. Set this
# to the Haiku id to make video imports cheaper/faster at some cost to quality.
ANTHROPIC_VIDEO_MODEL = os.environ.get("ANTHROPIC_VIDEO_MODEL", "claude-sonnet-5").strip()

# whisper.cpp (local voice transcription) — configurable binary + model path (spec §5d).
WHISPER_BIN = os.environ.get("WHISPER_BIN", "").strip()
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "").strip()

# Video import: Claude can't watch a video, so we sample frames with ffmpeg and read those
# with vision. ffmpeg is optional — without it, video import disables gracefully (rule 8).
FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg").strip()
VIDEO_FRAME_COUNT = int(os.environ.get("VIDEO_FRAME_COUNT", "9"))

# Google Drive import (spec §5c) — OAuth client secret + stored token + target folder.
# The Pi is a headless LAN device and Google rejects http://recipes.local redirects (only
# https or http://localhost are allowed), so we use the copy-paste code flow with a
# Desktop-type OAuth client and a localhost redirect. One consent covers import + backup.
GOOGLE_CLIENT_SECRETS = os.environ.get("GOOGLE_CLIENT_SECRETS", "").strip()
GOOGLE_OAUTH_REDIRECT = os.environ.get("GOOGLE_OAUTH_REDIRECT", "http://localhost").strip()
GOOGLE_TOKEN_PATH = os.environ.get(
    "GOOGLE_TOKEN_PATH", str(_REPO_ROOT / "backend" / "data" / "google_token.json")
).strip()
DRIVE_FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "").strip()


def media_root() -> Path:
    """Media root, created on demand. Originals may live on the NAS in production."""
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    return MEDIA_ROOT


# ---------------------------------------------------------------------------
# Chunk C — polish + backups
# ---------------------------------------------------------------------------
# Derived thumbnails live on LOCAL disk (fast, safe) even when originals are on the NAS.
# Default alongside the DB so they land on local disk wherever RECIPE_DB_PATH points.
THUMBS_DIR = Path(
    os.environ.get("THUMBS_DIR", str(DB_PATH.parent / "thumbs"))
).expanduser()
THUMB_MAX_PX = int(os.environ.get("THUMB_MAX_PX", "480"))


def thumbs_dir() -> Path:
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    return THUMBS_DIR


# Backups (spec §11). The destination folder, Drive folder name and weekly schedule are set in
# the admin console (Settings → Backups) and stored in the DB. These env values are only the
# starting defaults. Each run writes a fresh file and keeps BACKUP_KEEP in total (default: the
# current one and the previous one); the DB itself never lives here.
BACKUP_LOCAL_DIR = Path(
    os.environ.get("BACKUP_LOCAL_DIR", str(MEDIA_ROOT / "backups"))
).expanduser()
# How many backups to keep in total (the current one plus older ones), locally and on Drive.
# 2 = current + previous. 1 = keep only the latest.
BACKUP_KEEP = max(1, int(os.environ.get("BACKUP_KEEP", "2")))
BACKUP_FILENAME = os.environ.get(
    "BACKUP_FILENAME", os.environ.get("DRIVE_BACKUP_FILENAME", "recipes-backup.zip")
).strip()
# Legacy: a hand-made Drive folder id from the old setup. Used only until a folder is named
# in the console (the app now creates its own folder — Google only lets it write into those).
DRIVE_BACKUP_FOLDER_ID = os.environ.get("DRIVE_BACKUP_FOLDER_ID", "").strip()
