"""A long recipe written back as JSON can run past a small output cap; the reply then ends mid-object
and the import fails with "Claude did not return valid recipe JSON". Check the cap is generous and that a
reply cut off at the cap is reported honestly (not blamed on Claude's formatting)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app import config
from app.extraction import claude
from app.extraction.errors import ExtractionError

GOOD = {
    "title": "Go-To Ground Beef Meat Sauce", "description": None, "source_name": None,
    "source_handle": None, "servings_base": 6, "servings_unit": "servings", "total_time": 60,
    "groups": [{"name": None, "ingredients": [{"quantity": 1, "unit": "lb", "name": "ground beef",
                                               "note": None, "scalable": 1}]}],
    "steps": ["Brown the beef."], "equipment": [], "tags": {},
}


class FakeClient:
    """Plays the Anthropic client: records each call and replies with scripted (text, stop_reason)."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        text, stop = self.replies.pop(0)
        return SimpleNamespace(content=[SimpleNamespace(text=text)], stop_reason=stop)


@pytest.fixture()
def fake(monkeypatch):
    def install(replies):
        c = FakeClient(replies)
        monkeypatch.setattr(claude, "_client", lambda: c)
        return c
    return install


def test_the_output_cap_is_big_enough_for_a_long_recipe(fake):
    c = fake([("```json\n" + json.dumps(GOOD) + "\n```", "end_turn")])
    out = claude.structure_text("some page", {})
    assert out.title.startswith("Go-To Ground Beef")
    assert c.calls[0]["max_tokens"] >= 8192  # the old 2048 cut long recipes off mid-JSON


def test_the_cap_can_be_set_in_env(fake, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_MAX_TOKENS", 12000)
    c = fake([(json.dumps(GOOD), "end_turn")])
    claude.structure_text("some page", {})
    assert c.calls[0]["max_tokens"] == 12000


def test_a_reply_cut_off_at_the_limit_is_reported_as_too_long(fake):
    cut = json.dumps(GOOD)[:60]  # ends mid-object, like a reply stopped at the cap
    fake([(cut, "max_tokens"), (cut, "max_tokens")])
    with pytest.raises(ExtractionError) as e:
        claude.structure_text("some page", {})
    assert "too long" in str(e.value).lower() and "ANTHROPIC_MAX_TOKENS" in str(e.value)
    assert e.value.partial["raw"] == cut  # still handed to the review screen


def test_bad_json_that_was_not_cut_off_keeps_the_old_message(fake):
    fake([("not json at all", "end_turn"), ("still not json", "end_turn")])
    with pytest.raises(ExtractionError) as e:
        claude.structure_text("some page", {})
    assert "did not return valid recipe JSON" in str(e.value)


def test_a_cut_off_first_try_that_the_second_model_finishes_is_fine(fake):
    cut = json.dumps(GOOD)[:60]
    c = fake([(cut, "max_tokens"), (json.dumps(GOOD), "end_turn")])
    assert claude.structure_text("some page", {}).title.startswith("Go-To")
    assert len(c.calls) == 2
