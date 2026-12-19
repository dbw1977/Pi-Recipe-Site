"""Importing a recipe from a PDF (e.g. a page printed from a site that blocks scraping).

Claude is faked at its boundary; these check the wiring: the PDF reaches Claude as a document,
bad uploads are refused before spending anything, and the result is a draft — never published."""
from __future__ import annotations

import base64
from types import SimpleNamespace

import anthropic
import pytest
from fastapi.testclient import TestClient

from app import config
from app.extraction import claude
from app.extraction.draft import ExtractedRecipe
from app.extraction.errors import ExtractionError, FeatureUnavailable

PDF = b"%PDF-1.7\n%fake but well-formed enough for the header check\n"


def _recipe() -> ExtractedRecipe:
    return ExtractedRecipe(
        title="Twice-Baked Potato Cakes",
        source_name="NYT Cooking",
        servings_base=4,
        groups=[{"name": None, "ingredients": [
            {"quantity": 2, "unit": "lb", "name": "russet potatoes", "scalable": 1},
            {"quantity": None, "unit": None, "name": "salt", "note": "to taste", "scalable": 0},
        ]}],
        steps=["Bake the potatoes.", "Mash and chill."],
        tags={"Course": ["Main"]},
    )


def _post(client: TestClient, data: bytes = PDF, name: str = "recipe.pdf", ctype: str = "application/pdf"):
    return client.post("/api/imports/pdf", files={"file": (name, data, ctype)})


def test_status_reports_pdf_import(client: TestClient, monkeypatch):
    monkeypatch.setattr(claude, "available", lambda: False)
    assert client.get("/api/imports/status").json()["pdf"] is False
    monkeypatch.setattr(claude, "available", lambda: True)
    assert client.get("/api/imports/status").json()["pdf"] is True


def test_without_an_api_key_it_says_so(client: TestClient, monkeypatch):
    monkeypatch.setattr(claude, "available", lambda: False)
    r = _post(client)
    assert r.status_code == 503 and "ANTHROPIC_API_KEY" in r.json()["detail"]


def test_a_pdf_becomes_a_draft_that_needs_review(client: TestClient, monkeypatch):
    monkeypatch.setattr(claude, "available", lambda: True)
    seen = {}

    def fake(data, allowed):
        seen["data"] = data
        return _recipe()

    monkeypatch.setattr(claude, "extract_from_pdf", fake)
    r = _post(client)
    assert r.status_code == 200, r.text
    draft = r.json()["draft"]
    assert seen["data"] == PDF
    assert draft["status"] == "draft" and draft["source_type"] == "pdf"
    assert draft["source_name"] == "NYT Cooking"
    salt = next(i for g in draft["groups"] for i in g["ingredients"] if i["name"] == "salt")
    assert salt["scalable"] == 0
    assert "Main" in {t["name"] for t in draft["tags"]}  # resolved against the controlled vocabulary
    # In the Drafts queue, not the library: nothing is auto-published.
    assert client.get("/api/recipes").json() == []
    assert len(client.get("/api/drafts").json()) == 1


def test_a_file_that_is_not_a_pdf_is_refused_before_calling_claude(client: TestClient, monkeypatch):
    monkeypatch.setattr(claude, "available", lambda: True)
    monkeypatch.setattr(claude, "extract_from_pdf", lambda *a: pytest.fail("must not be called"))
    r = _post(client, b"<html>not a pdf</html>", "page.pdf")
    assert r.status_code == 400 and "doesn't look like a pdf" in r.json()["detail"].lower()
    assert _post(client, b"").status_code == 400
    assert client.get("/api/drafts").json() == []


def test_an_oversized_pdf_is_refused(client: TestClient, monkeypatch):
    monkeypatch.setattr(claude, "available", lambda: True)
    monkeypatch.setattr(claude, "extract_from_pdf", lambda *a: pytest.fail("must not be called"))
    monkeypatch.setattr(config, "PDF_MAX_MB", 1)
    r = _post(client, PDF + b"0" * (2 * 1024 * 1024))
    assert r.status_code == 400 and "limit is 1 MB" in r.json()["detail"]


def test_unreadable_claude_output_still_opens_a_review_draft(client: TestClient, monkeypatch):
    monkeypatch.setattr(claude, "available", lambda: True)

    def broken(*a):
        raise ExtractionError("Claude did not return valid recipe JSON.", partial={"raw": "```json {"})

    monkeypatch.setattr(claude, "extract_from_pdf", broken)
    r = _post(client)
    assert r.status_code == 200
    body = r.json()
    assert body["draft"]["source_type"] == "pdf" and "valid recipe JSON" in body["warning"]


def test_the_pdf_is_sent_to_claude_as_a_document(monkeypatch):
    calls = []

    def create(**kw):
        calls.append(kw)
        import json
        return SimpleNamespace(content=[SimpleNamespace(text=json.dumps({"title": "T", "groups": [], "steps": []}))],
                               stop_reason="end_turn")

    monkeypatch.setattr(claude, "_client", lambda: SimpleNamespace(messages=SimpleNamespace(create=create)))
    assert claude.extract_from_pdf(PDF, {}).title == "T"
    doc = calls[0]["messages"][0]["content"][0]
    assert doc["type"] == "document"
    assert doc["source"]["media_type"] == "application/pdf"
    assert base64.b64decode(doc["source"]["data"]) == PDF


class _FakeBadRequest(anthropic.BadRequestError):
    def __init__(self, message):
        self.message = message


def test_a_400_from_anthropic_shows_its_reason():
    out = claude._translate_api_error(_FakeBadRequest("PDF has too many pages (limit 100)."))
    assert isinstance(out, FeatureUnavailable)
    assert "too many pages" in out.message and "PDF" in out.message
