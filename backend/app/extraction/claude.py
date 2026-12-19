"""Anthropic (Claude) wrapper for extraction, structuring, tagging, equipment inference.

Every entry point degrades gracefully: with no ANTHROPIC_API_KEY set, `available()` is
False and callers raise FeatureUnavailable with a clear message (CLAUDE.md rule 8). The
`anthropic` SDK is imported lazily so the app runs even if the package isn't installed.
"""
from __future__ import annotations

import base64
import json

from .. import config
from .draft import ExtractedPlace, ExtractedRecipe, parse_extracted_json, parse_place_json
from .errors import ExtractionError, FeatureUnavailable

_SYSTEM = """You extract structured recipe data from messy sources (screenshots, pasted \
page text, voice transcripts). Return ONLY a single JSON object — no prose, no markdown \
fences. Match this schema exactly:

{
  "title": string,
  "description": string | null,        // one short line, NOT the blog story
  "source_name": string | null,        // site or account, e.g. "chacekitchen"
  "source_handle": string | null,      // e.g. "@chacekitchen" if visible
  "servings_base": integer | null,
  "servings_unit": string | null,      // "servings", "salads", "cups", ...
  "total_time": integer | null,        // minutes
  "groups": [
    { "name": string | null,           // e.g. "For the dressing"; null if ungrouped
      "ingredients": [
        { "quantity": number | null,   // null for "to taste" / assembly items
          "unit": string | null,       // canonical: tsp, tbsp, cup, g, oz, clove, slice, whole...
          "name": string,
          "note": string | null,       // "minced", "to taste", brand notes
          "scalable": 0 | 1 }          // 0 = never scale (salt to taste, garnishes, assembly)
      ] }
  ],
  "steps": [ string ],                 // may be empty (e.g. Instagram captions)
  "equipment": [ { "name": string, "inferred": 0 | 1 } ],  // see rules below
  "tags": { "Dimension": [ "TagName", ... ] }              // ONLY from the allowed list
}

Rules:
- Structured ingredients only. Split combined amounts; keep prep words ("minced") in note.
- Assembly items with no measurement get quantity=null, unit=null, scalable=0.
- "to taste"/garnish items: scalable=0, keep the phrase in note.
- Equipment: list tools explicitly named, AND infer the obvious ones from the steps
  (grill the steak -> grill; whisk the dressing -> whisk + mixing bowl). Mark every
  inferred tool inferred=1; tools named in the source inferred=0. Do not over-invent.
- Tags: choose ONLY from the allowed list provided. Omit a dimension if nothing fits.
- If steps are absent, return an empty steps array — do not invent steps."""


def available() -> bool:
    return bool(config.ANTHROPIC_API_KEY)


def _require() -> None:
    if not available():
        raise FeatureUnavailable(
            "Claude extraction is off because no Anthropic API key is set. "
            "Add ANTHROPIC_API_KEY to your .env to enable screenshot/voice/URL-fallback imports.",
            needs="ANTHROPIC_API_KEY",
        )


def _client():
    _require()
    try:
        import anthropic  # lazy: keeps the app runnable without the package
    except ImportError as e:  # pragma: no cover
        raise FeatureUnavailable(
            "The 'anthropic' package isn't installed. Run: pip install -r requirements.txt",
            needs="anthropic package",
        ) from e
    return anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)


def _allowed_tags_block(allowed_by_category: dict[str, list[str]]) -> str:
    lines = [f"- {cat}: {', '.join(names)}" for cat, names in allowed_by_category.items()]
    return "Allowed tags (choose only from these):\n" + "\n".join(lines)


def _translate_api_error(e: Exception) -> Exception:
    """Turn an Anthropic API error into a clean FeatureUnavailable (rule 8) so imports return
    a helpful 503 instead of a raw 500. Non-Anthropic errors pass through unchanged."""
    try:
        import anthropic
    except ImportError:
        return e
    if isinstance(e, anthropic.AuthenticationError):
        return FeatureUnavailable(
            "Your Anthropic API key was rejected (invalid or revoked). Update ANTHROPIC_API_KEY "
            "in your .env on the Pi and restart. (Ordinary recipe-site links still work without it.)",
            needs="ANTHROPIC_API_KEY",
        )
    if isinstance(e, anthropic.PermissionDeniedError):
        return FeatureUnavailable(
            "Anthropic denied the request — the key may lack access or the account has no credit. "
            "Check the Anthropic console (billing + the key), then try again.",
            needs="ANTHROPIC_API_KEY",
        )
    if isinstance(e, anthropic.RateLimitError):
        return FeatureUnavailable("Anthropic is rate-limiting right now — wait a moment and try again.")
    if isinstance(e, anthropic.APIConnectionError):
        return FeatureUnavailable("Couldn't reach the Anthropic API — check the Pi's internet, then try again.")
    if isinstance(e, anthropic.BadRequestError):
        # 400s are specific (PDF too long/protected, credit balance too low, ...): show Anthropic's own reason.
        why = (getattr(e, "message", "") or "").strip()[:300]
        return FeatureUnavailable(
            "Anthropic couldn't process that request" + (f": {why}" if why else ".")
            + " (If you just chose a PDF, it may be too large — about 32 MB or 100 pages — "
            "password-protected, or damaged.)"
        )
    if isinstance(e, anthropic.APIStatusError):
        return FeatureUnavailable(
            f"Anthropic returned an error (HTTP {getattr(e, 'status_code', '?')}). "
            "Check your key and credit balance, then try again."
        )
    return e


def _call_ex(content: list[dict], *, model: str, system: str = _SYSTEM) -> tuple[str, str | None]:
    """One Claude call. Returns (text, stop_reason); stop_reason is "max_tokens" if the reply
    was cut off at the output limit (so the JSON in it is incomplete)."""
    client = _client()
    try:
        msg = client.messages.create(
            model=model,
            max_tokens=config.ANTHROPIC_MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": content}],
        )
    except Exception as e:
        raise _translate_api_error(e) from e
    # Concatenate any text blocks in the response.
    text = "".join(getattr(b, "text", "") for b in msg.content).strip()
    return text, getattr(msg, "stop_reason", None)


def _call(content: list[dict], *, model: str, system: str = _SYSTEM) -> str:
    return _call_ex(content, model=model, system=system)[0]


def _extract(
    content: list[dict],
    allowed_by_category: dict[str, list[str]],
    *,
    system: str = _SYSTEM,
    models: tuple[str, ...] | None = None,
) -> ExtractedRecipe:
    """Call Claude, parse JSON. On parse failure retry once with the next model (spec §10).
    If still unparseable, raise ExtractionError with whatever we got so the router can still
    open a review screen."""
    models = models or (config.ANTHROPIC_MODEL, config.ANTHROPIC_FALLBACK_MODEL)
    tags_block = {"type": "text", "text": _allowed_tags_block(allowed_by_category)}
    body = content + [tags_block]

    last_raw, truncated = "", False
    for model in models:
        last_raw, stop = _call_ex(body, model=model, system=system)
        truncated = stop == "max_tokens"
        try:
            return parse_extracted_json(last_raw)
        except ValueError:
            continue  # retry once
    if truncated:
        # The reply hit the output limit, so the JSON is incomplete — say so, rather than blaming Claude.
        msg = (
            "This recipe was too long for the importer's reply limit, so it was cut off. Opening the "
            "review screen so you can finish it. (Raise ANTHROPIC_MAX_TOKENS in .env if this keeps happening.)"
        )
    else:
        msg = "Claude did not return valid recipe JSON. Opening the review screen so you can finish it."
    raise ExtractionError(msg, partial={"raw": last_raw[:2000]})


# --------------------------------------------------------------------------- #
# Public extraction entry points
# --------------------------------------------------------------------------- #
def extract_from_image(
    image_bytes: bytes, media_type: str, allowed_by_category: dict[str, list[str]]
) -> ExtractedRecipe:
    b64 = base64.standard_b64encode(image_bytes).decode("ascii")
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}},
        {"type": "text", "text": "Extract the recipe from this screenshot as JSON per the schema."},
    ]
    return _extract(content, allowed_by_category)


_PDF_INSTRUCTION = (
    "This PDF is a recipe — for example a recipe page printed or saved from a website. Read the whole "
    "document and extract the one recipe as JSON per the schema. Ignore page headers and footers, "
    "navigation, ads, comments and unrelated articles. Use the site name as source_name when it "
    "is shown (e.g. 'NYT Cooking') and the author's name if there is no site name."
)


def extract_from_pdf(pdf_bytes: bytes, allowed_by_category: dict[str, list[str]]) -> ExtractedRecipe:
    """Read a recipe PDF with Claude's native PDF support (text and layout, so no extra library)."""
    b64 = base64.standard_b64encode(pdf_bytes).decode("ascii")
    content = [
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": b64}},
        {"type": "text", "text": _PDF_INSTRUCTION},
    ]
    return _extract(content, allowed_by_category)


def extract_from_images(
    images: list[tuple[bytes, str]],
    allowed_by_category: dict[str, list[str]],
    *,
    instruction: str | None = None,
    transcript: str | None = None,
    models: tuple[str, ...] | None = None,
) -> ExtractedRecipe:
    """Extract one recipe from several images at once — multiple screenshots of the same
    recipe, or frames sampled from a video. `images` is a list of (bytes, media_type).
    `transcript` (optional) is the video's spoken narration — the frames show it, the
    transcript tells it, so together Claude captures amounts and steps far more completely."""
    content: list[dict] = []
    for img, media_type in images:
        b64 = base64.standard_b64encode(img).decode("ascii")
        content.append(
            {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}}
        )
    text = instruction or (
        "These images are frames sampled in order from a short recipe video. Read any on-screen "
        "text, captions, and ingredient overlays, and look at the dish, to extract the recipe as "
        "JSON per the schema. If the video doesn't spell out the steps, write concise steps from "
        "what the frames show. Combine information across all the frames into one recipe."
    )
    if transcript and transcript.strip():
        text += (
            "\n\nThe video's audio was auto-transcribed below. IF it is spoken cooking narration, "
            "treat it as the primary source for ingredients, amounts, and the order of steps, and "
            "use the frames to confirm and fill gaps. BUT many short videos (e.g. Instagram reels) "
            "just have background MUSIC — if the transcript looks like song lyrics or is unrelated "
            "to the recipe, IGNORE it entirely and rely on the frames' on-screen text. Also ignore "
            "intro/outro chatter and 'like and subscribe' calls.\n\n"
            "TRANSCRIPT:\n" + transcript.strip()[:12000]
        )
    content.append({"type": "text", "text": text})
    return _extract(content, allowed_by_category, models=models)


def structure_text(
    text: str,
    allowed_by_category: dict[str, list[str]],
    *,
    kind: str = "page text",
    max_chars: int = 12000,
) -> ExtractedRecipe:
    # max_chars: newsletter posts (Substack) bury the recipe after a long intro, so those
    # callers raise the cap; everything else keeps the default.
    content = [
        {"type": "text", "text": f"Structure this {kind} into recipe JSON per the schema:\n\n{text[:max_chars]}"},
    ]
    return _extract(content, allowed_by_category)


# --------------------------------------------------------------------------- #
# Places (Chunk D) — extract a restaurant/place recommendation from screenshot(s).
# --------------------------------------------------------------------------- #
_PLACE_SYSTEM = """You extract a single restaurant/place recommendation from screenshots (a \
friend's text, an Instagram post, a review). Return ONLY one JSON object — no prose, no \
markdown fences. Match this schema exactly:

{
  "name": string,                      // the place's name
  "place_type": string | null,         // restaurant | cafe | bar | takeout | food truck | bakery | ...
  "city": string | null,               // city or neighborhood if shown
  "address": string | null,            // street address if shown
  "our_notes": string | null,          // why it's recommended; any tips ("get there early")
  "source_name": string | null,        // who recommended it (the account/person), if visible
  "dishes": [ { "name": string, "note": string | null, "must_order": 0 | 1 } ],
  "cuisine": [ string ]                // ONLY from the allowed cuisines list
}

Rules:
- dishes are specific things to ORDER ("birria tacos", "the smash burger"), not menu sections.
- If the source raves about one dish, set must_order=1 for it.
- cuisine: choose ONLY from the allowed list provided; omit if unsure.
- Never invent a city or address that isn't shown."""


def extract_place_from_images(
    images: list[tuple[bytes, str]],
    allowed_cuisines: list[str],
    *,
    home_city: str = "",
) -> ExtractedPlace:
    """Extract one place recommendation from one or more screenshots."""
    content: list[dict] = []
    for img, media_type in images:
        b64 = base64.standard_b64encode(img).decode("ascii")
        content.append(
            {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}}
        )
    hint = "Allowed cuisines (choose only from these): " + ", ".join(allowed_cuisines)
    if home_city:
        hint += f"\nIf no city is shown, assume the home city: {home_city}."
    content.append({"type": "text", "text": "Extract the place recommendation as JSON.\n" + hint})

    last_raw = ""
    for model in (config.ANTHROPIC_MODEL, config.ANTHROPIC_FALLBACK_MODEL):
        last_raw = _call(content, model=model, system=_PLACE_SYSTEM)
        try:
            return parse_place_json(last_raw)
        except ValueError:
            continue
    raise ExtractionError(
        "Claude did not return valid place JSON. Opening the review screen so you can finish it.",
        partial={"raw": last_raw[:2000]},
    )


# --------------------------------------------------------------------------- #
# Recipe variations (Chunk F, spec §18) — generate a realistic structured variation of a
# saved recipe. A reasoning task, so it uses a stronger model (Sonnet by default).
# --------------------------------------------------------------------------- #
_BUILDER_SYSTEM = """You are a recipe developer. Given a SOURCE recipe (structured JSON) and \
a transformation request, write a NEW, realistic, coherent recipe that applies the request \
while preserving what still makes sense from the original. Return ONLY a single JSON object — \
no prose, no markdown fences — matching this schema exactly:

{
  "title": string,                     // reflects the variation (e.g. "Patty Melt ...")
  "description": string | null,        // one short line
  "servings_base": integer | null,
  "servings_unit": string | null,
  "total_time": integer | null,        // minutes
  "groups": [
    { "name": string | null,
      "ingredients": [
        { "quantity": number | null, "unit": string | null, "name": string,
          "note": string | null, "scalable": 0 | 1 } ] }
  ],
  "steps": [ string ],
  "equipment": [ { "name": string, "inferred": 0 | 1 } ],
  "tags": { "Dimension": [ "TagName", ... ] }
}

Rules:
- Realistic amounts, techniques, and times; structured ingredients only (split combined amounts).
- KITCHEN-FRIENDLY quantities: whole counts for count items; common fractions only.
- Assembly / "to taste" items: quantity=null, scalable=0, keep the phrase in note.
- Equipment: name required tools; infer the obvious ones and mark them inferred=1.
- Tags: choose ONLY from the allowed list provided; omit a dimension if nothing fits.
- Keep servings_base the same as the source unless the request implies a change.
- Do NOT copy the source author or source — this is a new AI-written variation."""


def generate_variation(
    source: dict, instruction: str, allowed_by_category: dict[str, list[str]]
) -> ExtractedRecipe:
    """Generate a structured variation of `source` per `instruction`. Raises FeatureUnavailable
    without a key, ExtractionError if the model won't return valid JSON after a retry."""
    _require()
    text = (
        "SOURCE RECIPE (structured JSON):\n"
        + json.dumps(source, ensure_ascii=False)
        + "\n\nTRANSFORMATION REQUEST:\n"
        + instruction.strip()
        + "\n\nReturn the NEW recipe as a single JSON object per the schema."
    )
    return _extract(
        [{"type": "text", "text": text}],
        allowed_by_category,
        system=_BUILDER_SYSTEM,
        models=(config.ANTHROPIC_BUILDER_MODEL, config.ANTHROPIC_BUILDER_MODEL),
    )


# --------------------------------------------------------------------------- #
# Grocery aisle categorization (Chunk E) — OPTIONAL. The deterministic list works
# without this; it just tidies items the built-in lookup left in "Other".
# --------------------------------------------------------------------------- #
_AISLE_SYSTEM = (
    "You sort grocery items into supermarket aisles. Reply with ONLY a JSON object mapping "
    "each item name to one aisle from this exact list: Produce, Meat & Seafood, Dairy & Eggs, "
    "Bakery, Pantry, Condiments, Spices, Frozen, Beverages, Other. No prose, no fences."
)


def categorize_aisles(names: list[str]) -> dict[str, str]:
    """Best-effort {name: aisle}. Returns {} on any trouble — never raises to the caller."""
    if not names or not available():
        return {}
    import json

    content = [{"type": "text", "text": "Items:\n" + "\n".join(f"- {n}" for n in names)}]
    try:
        raw = _call(content, model=config.ANTHROPIC_MODEL, system=_AISLE_SYSTEM)
        raw = raw.strip().strip("`")
        start, end = raw.find("{"), raw.rfind("}")
        data = json.loads(raw[start : end + 1]) if start != -1 else {}
        return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
    except Exception:
        return {}
