"""Titles, descriptions and tags, made to fit YouTube's limits."""
from __future__ import annotations

import re
from typing import Any, Iterable

from app.pipeline.writer import post_text

TITLE_LIMIT = 100  # characters
DESCRIPTION_LIMIT = 5000  # bytes of UTF-8
TAGS_LIMIT = 500  # characters, counting separators and the quotes YouTube adds around tags with spaces


def _plain(text: str) -> str:
    # YouTube rejects angle brackets in titles and descriptions.
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f<>]", "", str(text or ""))


def title(text: str, fallback: str = "Clip") -> str:
    clean = " ".join(_plain(text).split())
    if len(clean) > TITLE_LIMIT:
        clean = clean[:TITLE_LIMIT].rsplit(" ", 1)[0]
    return clean or fallback


def description(text: str) -> str:
    clean = _plain(text).strip()
    return clean.encode("utf-8")[:DESCRIPTION_LIMIT].decode("utf-8", "ignore").rstrip()


def tags(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    used = 0
    for value in values:
        tag = " ".join(_plain(value).replace(",", " ").replace('"', "").split()).lstrip("#")
        if not tag or tag.lower() in seen:
            continue
        cost = len(tag) + (2 if " " in tag else 0) + (1 if result else 0)
        if used + cost > TAGS_LIMIT:
            continue
        seen.add(tag.lower())
        result.append(tag)
        used += cost
    return result


def from_clip(clip: dict[str, Any], footer: str = "", extra_tags: Iterable[str] = ()) -> dict[str, Any]:
    """The generated title, caption, mentions and hashtags, plus the user's own footer and tags."""
    body = "\n\n".join(p for p in (post_text(clip, "youtube"), footer.strip()) if p)
    return {"title": title(clip.get("title", ""), f"Clip {clip.get('index', '')}".strip()),
            "description": description(body),
            "tags": tags([*(clip.get("hashtags") or []), *extra_tags])}
