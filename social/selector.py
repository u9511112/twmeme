"""Candidate filtering, scoring, and daily perception selection."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from urllib.parse import urlparse

from .config import ALLOWED_EXTENSIONS, Settings
from .models import Candidate
from .taxonomy import NON_MEME_TITLE_RE, STRONG_MEME_SIGNAL_TAGS, classify

RECENCY_HALF_LIFE_DAYS = 14.0
WEIGHTS = {
    "engagement": 0.45,
    "recency": 0.25,
    "meme_signal": 0.20,
    "content_richness": 0.10,
}
LOW_MEME_FORMAT_PENALTY = 0.15


@dataclass
class SelectionResult:
    platform: str
    chosen: Candidate | None
    run_date: date
    score: float = 0.0
    breakdown: dict = field(default_factory=dict)
    labels: dict = field(default_factory=dict)
    missing_fields: list[str] = field(default_factory=list)
    reason: str = ""
    excluded: dict[str, int] = field(default_factory=dict)
    eligible_total: int = 0
    media_verification: dict | None = None

    def to_dict(self) -> dict:
        return {
            "platform": self.platform,
            "run_date": self.run_date.isoformat(),
            "chosen_meme_id": self.chosen.id if self.chosen else None,
            "chosen_source_platform": self.chosen.platform if self.chosen else None,
            "score": round(self.score, 4),
            "breakdown": self.breakdown,
            "labels": self.labels,
            "missing_fields": self.missing_fields,
            "reason": self.reason,
            "excluded": self.excluded,
            "eligible_total": self.eligible_total,
            "media_verification": self.media_verification,
        }


def _age_days(fetched_at: datetime, now: datetime) -> float:
    f = fetched_at
    if f.tzinfo is None:
        f = f.replace(tzinfo=now.tzinfo)
    return max(0.0, (now - f).total_seconds() / 86400.0)


def _extension(url: str) -> str:
    return urlparse(url).path.lower()


def allowed_media(candidate: Candidate, platform: str) -> bool:
    if candidate.media_type != "image":
        return False
    url = (candidate.cached_url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return False
    exts = ALLOWED_EXTENSIONS.get(platform, (".jpeg", ".jpg", ".png"))
    return _extension(url).endswith(exts)


def _content_filters(candidate: Candidate, platform: str, settings: Settings,
                     excluded: Counter) -> tuple[bool, object | None]:
    if candidate.media_type != "image":
        excluded["media_type_not_image"] += 1
        return False, None
    if not (candidate.cached_url or "").strip():
        excluded["missing_cached_url"] += 1
        return False, None
    if not allowed_media(candidate, platform):
        excluded[f"extension_not_allowed_{platform}"] += 1
        return False, None
    if not candidate.tags and not (candidate.description or candidate.ocr_text):
        excluded["not_reviewable"] += 1
        return False, None
    if not candidate.tags:
        excluded["missing_tags"] += 1
        return False, None
    if NON_MEME_TITLE_RE.search(candidate.title or ""):
        excluded["not_meme_title_prefix"] += 1
        return False, None
    tax = classify({
        "title": candidate.title,
        "ocr_text": candidate.ocr_text,
        "description": candidate.description,
        "tags": candidate.tags,
    })
    if tax.risk:
        excluded["risk_filtered"] += 1
        return False, None
    if settings.exclude_low_meme_format and tax.low_meme_format:
        excluded["low_meme_format"] += 1
        return False, None
    if settings.require_meme_signal and not tax.strong_meme_signal:
        excluded["no_meme_signal"] += 1
        return False, None
    return True, tax


def rank_candidates(candidates: list[Candidate], platform: str, *, now: datetime,
                    recent_days: int, settings: Settings,
                    known_meme_ids: set[str] | None = None,
                    known_phash: set[str] | None = None,
                    exclude_meme_ids: set[str] | None = None,
                    exclude_phash: set[str] | None = None) -> SelectionResult:
    """Filter and score candidates; returns a SelectionResult without chosen set.

    Engagement is normalized as a percentile *within the same source platform*
    so a Threads/IG row with thousands of likes cannot drown out PTT rows.
    """
    excluded: Counter = Counter()
    known_meme_ids = known_meme_ids or set()
    known_phash = known_phash or set()
    exclude_meme_ids = exclude_meme_ids or set()
    exclude_phash = exclude_phash or set()

    eligible: list[tuple[Candidate, object]] = []
    for c in candidates:
        ok, tax = _content_filters(c, platform, settings, excluded)
        if not ok:
            continue
        if c.id in known_meme_ids:
            excluded["already_queued_or_posted_to_platform"] += 1
            continue
        if c.phash and c.phash in known_phash:
            excluded["phash_already_used_on_platform"] += 1
            continue
        if c.id in exclude_meme_ids:
            excluded["already_selected_today_other_platform"] += 1
            continue
        if c.phash and c.phash in exclude_phash:
            excluded["phash_duplicate_today"] += 1
            continue
        eligible.append((c, tax))

    if not eligible:
        return SelectionResult(
            platform=platform, chosen=None, run_date=now.date(),
            reason="no eligible candidates after filters", excluded=dict(excluded),
        )

    # Per-source engagement percentile among content-eligible candidates.
    by_source: dict[str, list[int]] = {}
    engagement_values: dict[str, int] = {}
    for c, _ in eligible:
        raw = c.like_count + 2 * c.comment_count + 3 * c.share_count
        engagement_values[c.id] = raw
        by_source.setdefault(c.platform, []).append(raw)

    def percentile(source: str, value: int) -> tuple[float, int]:
        vals = by_source.get(source, [])
        n = len(vals)
        if n < 2 or value <= 0:
            return 0.0, n
        below = sum(1 for v in vals if v < value)
        equal = sum(1 for v in vals if v == value)
        return (below + 0.5 * equal) / n, n

    scored: list[tuple[float, Candidate, object, dict]] = []
    for c, tax in eligible:
        raw = engagement_values[c.id]
        eng_pct, group_n = percentile(c.platform, raw)
        age = _age_days(c.fetched_at, now) if c.fetched_at else recent_days
        recency = math.pow(0.5, age / RECENCY_HALF_LIFE_DAYS)
        content = (
            (0.4 if (c.ocr_text or "").strip() else 0.0)
            + (0.3 if (c.description or "").strip() else 0.0)
            + (0.3 if len(c.tags) >= 3 else 0.0)
        )
        meme_component = 1.0 if tax.strong_meme_signal else 0.0
        penalty = LOW_MEME_FORMAT_PENALTY if tax.low_meme_format else 0.0
        score = (
            WEIGHTS["engagement"] * eng_pct
            + WEIGHTS["recency"] * recency
            + WEIGHTS["meme_signal"] * meme_component
            + WEIGHTS["content_richness"] * content
            - penalty
        )
        notes: list[str] = []
        if raw == 0:
            notes.append("engagement_all_zero_or_missing")
        if group_n < 2:
            notes.append("engagement_source_group_too_small")
        breakdown = {
            "source_platform": c.platform,
            "engagement_raw": raw,
            "source_group_size": group_n,
            "engagement_percentile": round(eng_pct, 4),
            "engagement_raw_evidence": {
                "like_count": c.like_count,
                "comment_count": c.comment_count,
                "share_count": c.share_count,
                "note": "0 may mean missing or no engagement (DB default is 0; no NULLs)",
            },
            "age_days": round(age, 2),
            "recency_score": round(recency, 4),
            "meme_signal": bool(tax.strong_meme_signal),
            "strong_meme_signal": bool(tax.strong_meme_signal),
            "low_meme_format": bool(tax.low_meme_format),
            "meme_signal_tags": sorted(set(c.tags) & STRONG_MEME_SIGNAL_TAGS),
            "low_meme_format_penalty": penalty,
            "content_richness": round(content, 3),
            "notes": notes,
        }
        scored.append((score, c, tax, breakdown))

    scored.sort(key=lambda t: (-t[0], -t[1].like_count, -(
        t[1].fetched_at.timestamp() if t[1].fetched_at else 0.0), t[1].id))
    best_score, best, best_tax, best_breakdown = scored[0]
    missing = best.missing_fields()
    reason_bits = [
        f"score={best_score:.3f}",
        f"engagement_p{best_breakdown['engagement_percentile']:.2f}({best.platform},n={best_breakdown['source_group_size']})",
        f"age={best_breakdown['age_days']:.1f}d",
        f"meme_signal={best_breakdown['meme_signal']}",
    ]
    if "engagement_all_zero_or_missing" in best_breakdown["notes"]:
        reason_bits.append("engagement=missing_or_zero")
    if missing:
        reason_bits.append("missing=" + ",".join(missing))
    return SelectionResult(
        platform=platform,
        chosen=best,
        run_date=now.date(),
        score=best_score,
        breakdown=best_breakdown,
        labels=best_tax.as_dict(),
        missing_fields=missing,
        reason="; ".join(reason_bits),
        excluded=dict(excluded),
        eligible_total=len(eligible),
    )


def select_for_day(candidates: list[Candidate], platforms: tuple[str, ...], *,
                   now: datetime, store, settings: Settings,
                   media_validator=None, max_verify_tries: int = 8) -> list[SelectionResult]:
    """Pick at most one meme per platform for the local run_date.

    Enforces dedup:
      - never reuse a meme already in the queue for that platform
      - never reuse a pHash already queued/posted for that platform
      - optionally pick distinct memes across platforms on the same day
      - skip a platform whose active slot for run_date already exists
      - if media_validator is supplied (e.g. --verify-media), verify the
        chosen image (HEAD/GET + dimensions) and fall back to the next
        candidate when the image is unusable for that platform.
    """
    run_date = now.date()
    results: list[SelectionResult] = []
    exclude_ids: set[str] = set()
    exclude_phashes: set[str] = set()
    for platform in platforms:
        slot = store.active_slot(platform, run_date)
        if slot is not None:
            results.append(SelectionResult(
                platform=platform, chosen=None, run_date=run_date,
                reason=f"daily slot already used: status={slot.status} meme_id={slot.meme_id}",
            ))
            continue
        verified_failed_ids: set[str] = set()
        verified_failed_phashes: set[str] = set()
        verification_notes: list[dict] = []
        final: SelectionResult | None = None
        for _ in range(max(1, max_verify_tries)):
            res = rank_candidates(
                candidates, platform, now=now, recent_days=settings.recent_days,
                settings=settings,
                known_meme_ids=store.known_meme_ids(platform),
                known_phash=store.known_phash(platform),
                exclude_meme_ids=(
                    (exclude_ids if settings.distinct_across_platforms else set())
                    | verified_failed_ids
                ),
                exclude_phash=(
                    (exclude_phashes if settings.distinct_across_platforms else set())
                    | verified_failed_phashes
                ),
            )
            if res.chosen is None or media_validator is None:
                final = res
                break
            verdict = media_validator(platform, res.chosen)
            if verdict.get("ok"):
                res.media_verification = verdict
                if verification_notes:
                    res.excluded = dict(res.excluded)
                    res.excluded["media_verification_failed_before_choice"] = len(verification_notes)
                final = res
                break
            verified_failed_ids.add(res.chosen.id)
            if res.chosen.phash:
                verified_failed_phashes.add(res.chosen.phash)
            verification_notes.append({
                "meme_id": res.chosen.id,
                "platform": platform,
                "code": verdict.get("code"),
                "error": verdict.get("error"),
                "reason": verdict.get("reason"),
            })
        assert final is not None
        if verification_notes:
            final.excluded = dict(final.excluded)
            final.excluded["media_verification_failed"] = len(verification_notes)
            final.media_verification = dict(final.media_verification or {})
            final.media_verification["rejected_before"] = verification_notes
        results.append(final)
        if final.chosen is not None and settings.distinct_across_platforms:
            exclude_ids.add(final.chosen.id)
            if final.chosen.phash:
                exclude_phashes.add(final.chosen.phash)
    return results
