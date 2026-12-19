"""PDF import: a recipe saved or printed as a PDF (spec §5).

Some sites (NYT Cooking, for one) refuse automated fetching, but you can still print a page you
have access to as a PDF. Claude reads the PDF directly, so this needs no extra library.
Nothing is published: the result is a draft to review, like every other import.
"""
from __future__ import annotations

import sqlite3

from .. import config
from . import claude
from .draft import to_recipe_input
from .errors import FeatureUnavailable
from .tags import load_tag_index
from .url_import import ImportResult


class NotAPdf(ValueError):
    """The upload isn't a usable PDF (wrong file type, empty, or too big)."""


def check_pdf(data: bytes) -> None:
    if not data:
        raise NotAPdf("That file is empty.")
    if not data.lstrip()[:5] == b"%PDF-":
        raise NotAPdf("That doesn't look like a PDF. Choose a .pdf file (on a Mac: Print → Save as PDF).")
    limit = config.PDF_MAX_MB * 1024 * 1024
    if len(data) > limit:
        raise NotAPdf(f"That PDF is {len(data) // (1024 * 1024)} MB; the limit is {config.PDF_MAX_MB} MB.")


def import_pdf(conn: sqlite3.Connection, data: bytes) -> ImportResult:
    if not claude.available():
        raise FeatureUnavailable(
            "PDF import needs the Anthropic API (Claude reads the PDF). "
            "Add ANTHROPIC_API_KEY to your .env to enable it.",
            needs="ANTHROPIC_API_KEY",
        )
    check_pdf(data)
    tag_index = load_tag_index(conn)
    extracted = claude.extract_from_pdf(data, tag_index.allowed_by_category)
    # No hero image: a PDF's pictures aren't pulled out. Add a photo on the review screen if you like.
    recipe = to_recipe_input(extracted, source_type="pdf", tag_index=tag_index)
    return ImportResult(recipe=recipe, media=[])
