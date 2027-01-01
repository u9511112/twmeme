"""Data models shared by selector, queue, publisher and platform clients."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime

STATUSES = (
    "pending_review",
    "approved",
    "publishing",
    "posted",
    "retry_wait",
    "failed",
    "rejected",
    "skipped",
    "verify_required",
)

ACTIVE_SLOT_STATUSES = (
    "pending_review",
    "approved",
    "publishing",
    "posted",
    "retry_wait",
    "verify_required",
    "failed",
)


@dataclass
class Candidate:
    id: str
    platform: str
    source_url: str
    media_url: str
    cached_url: str | None
    media_type: str
    title: str | None
    ocr_text: str | None
    description: str | None
    tags: list[str]
    like_count: int
    share_count: int
    comment_count: int
    trending_score: float
    fetched_at: datetime
    width: int | None = None
    height: int | None = None
    phash: str | None = None

    @classmethod
    def from_row(cls, row) -> "Candidate":
        data = dict(row)
        tags = data.get("tags") or []
        if isinstance(tags, str):
            tags = []
        fetched = data.get("fetched_at")
        if isinstance(fetched, str):
            try:
                fetched = datetime.fromisoformat(fetched)
            except ValueError:
                fetched = None
        return cls(
            id=str(data["id"]),
            platform=str(data.get("platform") or ""),
            source_url=str(data.get("source_url") or ""),
            media_url=str(data.get("media_url") or ""),
            cached_url=data.get("cached_url"),
            media_type=str(data.get("media_type") or "image"),
            title=data.get("title"),
            ocr_text=data.get("ocr_text"),
            description=data.get("description"),
            tags=[str(t) for t in tags if str(t).strip()],
            like_count=int(data.get("like_count") or 0),
            share_count=int(data.get("share_count") or 0),
            comment_count=int(data.get("comment_count") or 0),
            trending_score=float(data.get("trending_score") or 0.0),
            fetched_at=fetched,
            width=data.get("width"),
            height=data.get("height"),
            phash=data.get("phash"),
        )

    def missing_fields(self) -> list[str]:
        """Honest list of fields that are absent, without treating 0 as absent
        unless every engagement signal is 0 (the DB default, so missing vs zero
        cannot be distinguished for interaction counts)."""
        missing: list[str] = []
        if not (self.cached_url or "").strip():
            missing.append("cached_url")
        if not (self.title or "").strip():
            missing.append("title")
        if not (self.ocr_text or "").strip():
            missing.append("ocr_text")
        if not (self.description or "").strip():
            missing.append("description")
        if not self.tags:
            missing.append("tags")
        if self.width is None or self.height is None:
            missing.append("width_height")
        if self.like_count == 0 and self.comment_count == 0 and self.share_count == 0:
            missing.append("engagement_all_zero_or_missing")
        if self.trending_score == 0:
            missing.append("trending_score_zero_or_missing")
        if not self.share_count:
            missing.append("share_count_zero_or_missing")
        return missing


@dataclass
class SocialPost:
    id: str
    platform: str
    meme_id: str
    meme_phash: str
    run_date: date
    status: str
    caption: str
    image_url: str
    target_url: str
    idempotency_key: str
    score: float = 0.0
    labels: dict = field(default_factory=dict)
    missing_fields: list[str] = field(default_factory=list)
    reason: str = ""
    scheduled_for: datetime | None = None
    attempts: int = 0
    max_attempts: int = 3
    next_attempt_at: datetime | None = None
    remote_container_id: str | None = None
    remote_post_id: str | None = None
    fb_comment_id: str | None = None
    fb_comment_error: str | None = None
    last_error: str | None = None
    meta: dict = field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    posted_at: datetime | None = None


@dataclass
class PlatformRequest:
    platform: str
    image_url: str
    caption: str
    target_url: str
    meme_id: str
    idempotency_key: str
    title: str = ""


@dataclass
class PublishResult:
    remote_id: str
    container_id: str | None = None
    raw: dict = field(default_factory=dict)


class PlatformError(Exception):
    """Structured error from a platform client."""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False,
                 ambiguous: bool = False, code: str | None = None,
                 reset_container: bool = False, container_status: str | None = None):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.ambiguous = ambiguous
        self.code = code
        self.reset_container = reset_container
        self.container_status = container_status

    def to_dict(self) -> dict:
        return {
            "message": str(self),
            "status": self.status,
            "retryable": self.retryable,
            "ambiguous": self.ambiguous,
            "code": self.code,
            "reset_container": self.reset_container,
            "container_status": self.container_status,
        }


class CredentialMissing(PlatformError):
    def __init__(self, platform: str, missing: list[str]):
        super().__init__(
            f"{platform}: missing credential env var(s): {', '.join(missing)}",
            retryable=False,
            code="credentials_missing",
        )
        self.platform = platform
        self.missing = missing


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
