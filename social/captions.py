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


def build_caption(candidate: Candidate, platform: str, site_base: str, *,
                  hashtag_limit: int = 5) -> str:
    """Compose a caption using only fields that exist on the row.

    Missing OCR/description is omitted, not invented. The target link is
    always appended so the post points back to the source page on tw-meme.com.
    """
    platform = platform.lower()
    limit = MAX_LEN.get(platform, 500)
    title = clean_title(candidate.title)
    desc = _clean(candidate.description, 90)
    ocr = _clean(candidate.ocr_text, 60)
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
    link = f"看更多迷因 👉 {site_base.rstrip('/')}/meme/{candidate.id}"

    parts: list[str] = [title]
    if desc and desc not in title:
        parts.append(desc)
    if ocr and ocr not in title and ocr not in desc:
        parts.append(f"「{ocr}」")
    parts.append(tag_line)
    parts.append(link)

    caption = "\n\n".join(parts)
    if len(caption) <= limit:
        return caption

    # Trim the descriptive middle first, keep title, hashtags, and link.
    compact = "\n\n".join(p for p in (title, tag_line, link) if p)
    if len(compact) <= limit:
        return compact
    short_link = f"{site_base.rstrip('/')}/meme/{candidate.id}"
    base = f"{_clean(title, max(10, limit - len(short_link) - 2))}\n{short_link}"
    return base[:limit]


def build_captions(candidate: Candidate, site_base: str) -> dict[str, str]:
    return {p: build_caption(candidate, p, site_base) for p in ("threads", "instagram", "facebook")}
