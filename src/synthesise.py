from __future__ import annotations

import json
import os
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

from anthropic import Anthropic

MODEL = "claude-sonnet-5-6"
# This model always thinks, and thinking counts toward max_tokens, so the limits
# leave room for it on top of the JSON. Low effort keeps thinking (and cost) down.
OUTPUT_CONFIG = {"effort": "low"}
MAX_TOKENS = 8000
DATE_MAX_TOKENS = 2000
EXCERPT_CHARS = 1500
PROMPT_PATH = Path("prompts/synthesise.md")

_USAGE_FIELDS = (
    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens",
)
_usage: dict[str, Counter] = {}  # token totals for this run, by call type


class SynthesiseError(RuntimeError):
    pass


def _client() -> Anthropic:
    return Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], timeout=120, max_retries=2)


def _format_items(items: list[dict[str, Any]]) -> str:
    blocks = []
    for it in items:
        title = it.get("title", "").strip()
        source = it.get("source", "").strip()
        excerpt = (it.get("extracted_text") or it.get("summary") or "").strip()[:EXCERPT_CHARS]
        blocks.append(f"Source: {source}\nTitle: {title}\nExcerpt:\n{excerpt}")
    return "\n\n---\n\n".join(blocks)


def _build_system() -> str:
    """Static instructions. Must be byte-identical for every call in a run, or
    prompt caching silently stops working: per-cluster values belong in
    _build_user_message."""
    template = PROMPT_PATH.read_text(encoding="utf-8")
    return template.replace("{year}", str(date.today().year))


def _build_user_message(items: list[dict[str, Any]]) -> str:
    sources = sorted({it.get("source", "") for it in items if it.get("source")})
    return (
        f"Reference date (only for choosing the year of a date): {date.today().isoformat()}\n"
        f"This cluster has {len(items)} item(s), from sources: {', '.join(sources)}.\n\n"
        f"Items:\n\n{_format_items(items)}\n\n"
        "Return ONLY the JSON object."
    )


def _record_usage(label: str, usage: Any) -> None:
    totals = _usage.setdefault(label, Counter())
    totals["calls"] += 1
    for field in _USAGE_FIELDS:
        totals[field] += getattr(usage, field, None) or 0


def usage_summary() -> list[str]:
    """One log line per call type with this run's token totals."""
    return [
        f"usage[{label}]: {t['calls']} call(s) on {MODEL} — "
        f"input {t['input_tokens']}, cache write {t['cache_creation_input_tokens']}, "
        f"cache read {t['cache_read_input_tokens']}, output {t['output_tokens']}"
        for label, t in _usage.items()
    ]


def _response_text(msg: Any) -> str:
    """Join text blocks; newer models can put thinking blocks before the text."""
    text = "".join(b.text for b in msg.content if b.type == "text")
    if not text:
        raise SynthesiseError(f"no text in response (stop_reason={msg.stop_reason})")
    return text


def _extract_json(text: str) -> str:
    """Extract a JSON object from a model response. Handles bare JSON, JSON
    wrapped in markdown code fences, and JSON with leading/trailing text."""
    s = text.strip()
    # strip ```json ... ``` or ``` ... ``` fences
    if s.startswith("```"):
        first_nl = s.find("\n")
        if first_nl != -1:
            s = s[first_nl + 1:]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
    s = s.strip()
    # locate object boundaries
    start = s.find("{")
    end = s.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise SynthesiseError(f"no JSON object found in response: {text[:200]!r}")
    return s[start:end + 1]


def synthesise(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Send a cluster's items to Claude and return the synthesis JSON."""
    if not items:
        raise SynthesiseError("synthesise called with empty items")

    msg = _client().messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        output_config=OUTPUT_CONFIG,
        system=[{
            "type": "text",
            "text": _build_system(),
            "cache_control": {"type": "ephemeral"},
        }],
        messages=[{"role": "user", "content": _build_user_message(items)}],
    )
    _record_usage("synthesis", msg.usage)

    extracted = _extract_json(_response_text(msg))
    try:
        data = json.loads(extracted)
    except json.JSONDecodeError as e:
        raise SynthesiseError(f"Claude returned non-JSON: {extracted[:200]!r}") from e

    if data.get("skip"):
        return None

    title = (data.get("title") or "").strip()
    summary = (data.get("summary") or "").strip()
    if not title or not summary:
        raise SynthesiseError(f"Claude response missing title or summary: {data}")

    category = (data.get("category") or "").strip().lower()
    if category not in ("news", "event", "place", "culture"):
        category = None  # will fall back to source default at entry-build time

    event_start = (data.get("event_start") or None)
    event_end = (data.get("event_end") or None)
    event_name = (data.get("event_name") or None)
    ig_caption = (data.get("ig_caption") or None)
    ig_caption_long = (data.get("ig_caption_long") or None)
    ig_hashtags_raw = data.get("ig_hashtags")
    ig_hashtags = json.dumps(ig_hashtags_raw, ensure_ascii=False) if ig_hashtags_raw else None
    venue      = (data.get("venue") or "").strip() or None
    ig_mention_raw = (data.get("ig_mention") or "").strip().lstrip("@") or None
    listicle_raw = data.get("listicle_items")
    listicle_items = json.dumps(listicle_raw, ensure_ascii=False) if listicle_raw else None
    highlight = (data.get("highlight") or "").strip() or None

    return {
        "title": title,
        "summary": summary,
        "framing_note": (data.get("framing_note") or None),
        "read_for": data.get("read_for") or None,
        "category": category,
        "event_start": event_start,
        "event_end": event_end,
        "event_name": event_name,
        "ig_caption": ig_caption,
        "ig_caption_long": ig_caption_long,
        "ig_hashtags": ig_hashtags,
        "venue": venue,
        "ig_mention": ig_mention_raw,
        "listicle_items": listicle_items,
        "highlight": highlight,
    }


def extract_event_dates(cluster: dict[str, Any]) -> tuple[str | None, str | None]:
    """Lightweight date extraction for event clusters whose items have been pruned.

    Uses the cluster's stored title + summary rather than re-fetching source items.
    Returns (event_start, event_end) as ISO strings, or (None, None) if the text
    has no usable date. Raises SynthesiseError/ValueError if the reply can't be
    parsed, and lets API errors through so the caller can retry those.
    """
    title = (cluster.get("title") or "").strip()
    summary = (cluster.get("summary") or "").strip()
    if not title:
        return None, None

    prompt = (
        "Extract the event date(s) from this Toulouse event digest entry.\n"
        f"Title: {title}\n"
        f"Summary: {summary[:400]}\n\n"
        "Rules:\n"
        "- Only extract event_start from EXPLICIT day numbers (e.g. 'le 23 mai', 'samedi 14 juin'). "
        "Do NOT resolve relative expressions like 'ce soir', 'demain', 'samedi prochain', 'ce week-end' "
        "— these are only valid at publication time and will produce wrong dates during backfill. "
        "Return null if only relative expressions are present.\n"
        "- event_end: only for genuinely continuous multi-day events, not discrete separate dates.\n"
        f"- This entry was written on {(cluster.get('last_synthesised_at') or '')[:10]}. If no year is stated, "
        "pick the one that puts the date closest to then (in an entry written in December, "
        "'5 janvier' means the following January).\n\n"
        'Return ONLY: {"event_start": "YYYY-MM-DD" or null, "event_end": "YYYY-MM-DD" or null}'
    )
    msg = _client().messages.create(
        model=MODEL,
        max_tokens=DATE_MAX_TOKENS,
        output_config=OUTPUT_CONFIG,
        messages=[{"role": "user", "content": prompt}],
    )
    _record_usage("date backfill", msg.usage)
    data = json.loads(_extract_json(_response_text(msg)))
    return data.get("event_start") or None, data.get("event_end") or None
