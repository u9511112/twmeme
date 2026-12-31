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

    Social captions stay short: title + hashtags + link only. AI image
    descriptions and OCR paragraphs are dropped, not invented. The target
    link is handled per-platform.
    """
    platform = platform.lower()
    limit = MAX_LEN.get(platform, 500)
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
    else:  # threads and others
        link = f"看更多迷因 👉 {site_base.rstrip('/')}/meme/{candidate.id}"
    
    # Calculate suffix first, then truncate title to fit
    suffix = link if platform != "facebook" else ""
    available_for_title = max(10, limit - len(suffix) - 2)
    cleaned_title = _clean(title, available_for_title)
    
    parts: list[str] = [cleaned_title, tag_line]
    if platform != "facebook":
        parts.append(link)
    
    caption = "\n\n".join(p for p in parts if p)
    if len(caption) <= limit:
        return caption
    
    # Final fallback: just truncate the whole caption to limit
    return caption[:limit]


def build_captions(candidate: Candidate, site_base: str) -> dict[str, str]:
    return {p: build_caption(candidate, p, site_base) for p in ("threads", "instagram", "facebook")}