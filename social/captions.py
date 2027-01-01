"""Platform caption generation from real DB fields only (no fabricated facts)."""

from __future__ import annotations

import re

from .models import Candidate
from .taxonomy import hashtags

MAX_LEN = {"threads": 500, "instagram": 2200, "facebook": 63206}


def _clean(text: str | None, limit: int) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def clean_title(title: str | None) -> str:
    t = _clean(title, 120)
    t = re.sub(r"^(\[[^\]]+\]\s*)+", "", t).strip()
    t = re.sub(r"^Re:\s*", "", t, flags=re.IGNORECASE).strip()
    return t or "今日迷因"


def clean_oneshot(title: str | None) -> str:
    """One-liner for Threads: drop bracket prefixes, trailing hashtags and
    「看更多迷因」 noise. Keep the title's own words only (no invented copy)."""
    t = clean_title(title)
    t = re.sub(r"\s*#\S+", "", t).strip()
    t = re.sub(r"看更多迷因\s*👉?", "", t).strip()
    t = _clean(t, 100)
    return t or "今日迷因"


def build_caption(candidate: Candidate, platform: str, site_base: str, *,
                  hashtag_limit: int = 5) -> str:
    """Compose a caption using only fields that exist on the row.

    Threads: one-line hook + direct link, no hashtags, no 「看更多迷因」.
    Facebook: title + hashtags (link goes in the first comment).
    Instagram: title + hashtags + link-in-bio line.
    AI image descriptions and OCR paragraphs are dropped, not invented.
    """
    platform = platform.lower()
    limit = MAX_LEN.get(platform, 500)
    site = site_base.rstrip("/")

    if platform == "threads":
        hook = clean_oneshot(candidate.title)
        link = f"{site}/meme/{candidate.id}"
        caption = f"{hook}\n{link}"
        if len(caption) > limit:
            caption = f"{_clean(hook, max(10, limit - len(link) - 1))}\n{link}"
        return caption[:limit]

    title = clean_title(candidate.title)
    tags = hashtags(
        {
            "title": candidate.title,
            "ocr_text": candidate.ocr_text,
            "description": candidate.description,
            "tags": candidate.tags,
        },
        max_tags=hashtag_limit,
    )
    tag_line = " ".join(f"#{t}" for t in tags)

    # Platform-specific link handling
    if platform == "facebook":
        link = ""  # Link goes in first comment
    elif platform == "instagram":
        link = "看更多迷因 👉 連結在個人檔案 (Link in bio)"
    else:  # others
        link = f"看更多迷因 👉 {site}/meme/{candidate.id}"

    parts: list[str] = [title, tag_line, link]

    caption = "\n\n".join(p for p in parts if p)
    if len(caption) <= limit:
        return caption

    tail = "\n\n".join(p for p in (tag_line, link) if p)
    if not tail:
        return _clean(title, limit)
    title_room = limit - len(tail) - 2
    if title_room < 10:
        return tail[:limit]
    return f"{_clean(title, title_room)}\n\n{tail}"[:limit]


def build_captions(candidate: Candidate, site_base: str) -> dict[str, str]:
    return {p: build_caption(candidate, p, site_base) for p in ("threads", "instagram", "facebook")}