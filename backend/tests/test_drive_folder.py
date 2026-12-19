"""Choosing the Drive import folder by pasting its link (instead of editing .env)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import config
from app.extraction import drive
from app.extraction.errors import FeatureUnavailable

FID = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
FOLDER = "application/vnd.google-apps.folder"


class _Req:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class FakeService:
    def __init__(self, items):
        self.items = items
        self.asked = []

    def files(self):
        return self

    def get(self, fileId, fields=None):
        self.asked.append(fileId)

        def go():
            if fileId not in self.items:
                err = RuntimeError("not found")
                err.resp = type("R", (), {"status": 404})()
                raise err
            return self.items[fileId]
        return _Req(go)


@pytest.fixture()
def gdrive(client: TestClient, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_CLIENT_SECRETS", "/x/client_secret.json")
    monkeypatch.setattr(config, "DRIVE_FOLDER_ID", "")
    svc = FakeService({FID: {"id": FID, "name": "Recipes", "mimeType": FOLDER, "trashed": False},
                       "afile00000000": {"id": "afile00000000", "name": "x.pdf", "mimeType": "application/pdf"},
                       "gone000000000": {"id": "gone000000000", "name": "Old", "mimeType": FOLDER, "trashed": True}})
    monkeypatch.setattr(drive, "_load_credentials", lambda: object())
    monkeypatch.setattr(drive, "_lazy_imports", lambda: (None, None, None, lambda *a, **k: svc, None))
    return svc


@pytest.mark.parametrize("pasted", [
    f"https://drive.google.com/drive/folders/{FID}",
    f"https://drive.google.com/drive/folders/{FID}?usp=sharing",
    f"https://drive.google.com/drive/u/1/folders/{FID}",
    f"https://drive.google.com/open?id={FID}",
    f"  {FID}  ",
])
def test_link_shapes_that_work(pasted):
    assert drive.parse_folder_id(pasted) == FID


@pytest.mark.parametrize("pasted,msg", [
    ("", "Paste the link"),
    ("https://drive.google.com/file/d/abcdefghijklmnop/view", "single file"),
    ("hello there", "doesn't look like"),
])
def test_bad_links_are_explained(pasted, msg):
    with pytest.raises(FeatureUnavailable, match=msg):
        drive.parse_folder_id(pasted)


def test_pasting_a_link_saves_the_folder_and_the_card_unlocks(client, gdrive):
    assert client.get("/api/google/status").json()["drive_import_folder"] is False
    r = client.put("/api/imports/drive/folder", json={"link": f"https://drive.google.com/drive/folders/{FID}?usp=sharing"})
    assert r.status_code == 200 and r.json() == {"name": "Recipes"}
    s = client.get("/api/google/status").json()
    assert s["drive_import_folder"] is True and s["drive_import_folder_name"] == "Recipes"
    assert gdrive.asked == [FID]
    assert drive.available() and drive.import_folder_id() == FID


def test_the_saved_folder_is_what_gets_scanned(client, gdrive):
    client.put("/api/imports/drive/folder", json={"link": FID})
    assert drive.import_folder_id() == FID  # scan() builds its query from this


def test_a_pasted_folder_wins_over_the_env_value_and_clearing_falls_back(client, gdrive, monkeypatch):
    monkeypatch.setattr(config, "DRIVE_FOLDER_ID", "fromenv0000000")
    assert drive.import_folder_id() == "fromenv0000000"
    client.put("/api/imports/drive/folder", json={"link": FID})
    assert drive.import_folder_id() == FID
    assert client.delete("/api/imports/drive/folder").status_code == 200
    assert drive.import_folder_id() == "fromenv0000000"
    assert drive.import_folder_name() == ""


def test_a_file_a_trashed_folder_and_an_unreachable_folder_are_refused_and_nothing_is_saved(client, gdrive):
    for link, msg in [("afile00000000", "isn't a Drive folder"),
                      ("gone000000000", "isn't a Drive folder"),
                      ("nope0000000000", "can't open that folder")]:
        r = client.put("/api/imports/drive/folder", json={"link": link})
        assert r.status_code == 400 and msg in r.json()["detail"], (link, r.text)
    assert client.get("/api/google/status").json()["drive_import_folder"] is False


def test_without_an_oauth_client_it_says_so(client, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_CLIENT_SECRETS", "")
    r = client.put("/api/imports/drive/folder", json={"link": FID})
    assert r.status_code == 503 and "OAuth" in r.json()["detail"]
