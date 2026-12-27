"""Configuration and credential-name checks (never returns secret values)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

try:  # Windows Python 3.12 needs tzdata for IANA zones; fall back to fixed +08:00.
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

TAIPEI_FIXED = timezone(timedelta(hours=8), "Asia/Taipei")

DEFAULT_PLATFORMS = ("threads", "instagram", "facebook")

# Official API docs (checked 2026-12-26):
# - Threads: https://developers.facebook.com/documentation/threads/posts.md
#   https://developers.facebook.com/documentation/threads/overview
# - Instagram: https://developers.facebook.com/documentation/instagram-platform/content-publishing
# - Facebook Pages: https://developers.facebook.com/documentation/pages-api/posts
#   https://developers.facebook.com/docs/graph-api/reference/page/photos
CREDENTIAL_NAMES = {
    "threads": ("THREADS_USER_ID", "THREADS_ACCESS_TOKEN"),
    "instagram": ("IG_USER_ID", "IG_ACCESS_TOKEN"),
    "facebook": ("FB_PAGE_ID", "FB_PAGE_ACCESS_TOKEN"),
}

REQUIRED_PERMISSIONS = {
    "threads": ("threads_basic", "threads_content_publish"),
    # Facebook Login (graph.facebook.com) flow. Instagram Login
    # (graph.instagram.com) uses instagram_business_basic +
    # instagram_business_content_publish instead.
    "instagram": ("instagram_basic", "instagram_content_publish"),
    "facebook": ("pages_manage_posts", "pages_read_engagement", "pages_show_list"),
}

# Per-platform allowed image URL extensions, per official docs:
# Threads: JPEG/PNG; Instagram: JPEG only; Facebook Page photos: JPEG/PNG.
ALLOWED_EXTENSIONS = {
    "threads": (".jpeg", ".jpg", ".png"),
    "instagram": (".jpeg", ".jpg"),
    "facebook": (".jpeg", ".jpg", ".png"),
}

PLATFORM_LABELS = {
    "threads": "Threads",
    "instagram": "Instagram",
    "facebook": "Facebook 粉專",
}


def get_timezone(name: str = "Asia/Taipei"):
    if name in ("Asia/Taipei", "UTC+8", "UTC+08:00"):
        return TAIPEI_FIXED
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return TAIPEI_FIXED


def parse_hhmm(value: str) -> time:
    parts = str(value).strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"schedule time must be HH:MM, got {value!r}")
    return time(int(parts[0]), int(parts[1]))


@dataclass
class Settings:
    platforms: tuple[str, ...] = DEFAULT_PLATFORMS
    tz_name: str = "Asia/Taipei"
    schedule_time: str = "20:00"
    per_platform_per_day: int = 1
    recent_days: int = 30
    max_attempts: int = 3
    retry_base_seconds: int = 60
    retry_max_seconds: int = 3600
    request_timeout_seconds: int = 30
    sqlite_path: str = "social_state.db"
    site_base: str = "https://tw-meme.com"
    distinct_across_platforms: bool = True
    require_meme_signal: bool = True
    graph_version: str = "v27.0"
    threads_base_url: str = "https://graph.threads.com/v1.0"
    graph_base_url: str = "https://graph.facebook.com"
    # Safety gates: live posting requires both the CLI flag and this env value.
    live_ack_env: str = "SOCIAL_LIVE_PUBLISH_ACK"
    live_ack_value: str = "YES_POST_TO_SOCIAL"
    extra: dict = field(default_factory=dict)

    @property
    def tz(self):
        return get_timezone(self.tz_name)

    @property
    def schedule_clock(self) -> time:
        return parse_hhmm(self.schedule_time)

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        env = os.environ if env is None else env
        platforms_raw = env.get("SOCIAL_PLATFORMS", ",".join(DEFAULT_PLATFORMS))
        platforms = tuple(p.strip().lower() for p in platforms_raw.split(",") if p.strip())
        if not platforms:
            platforms = DEFAULT_PLATFORMS
        unknown = [p for p in platforms if p not in CREDENTIAL_NAMES]
        if unknown:
            raise ValueError(f"unknown SOCIAL_PLATFORMS entries: {unknown}")
        return cls(
            platforms=platforms,
            tz_name=env.get("SOCIAL_TZ", "Asia/Taipei"),
            schedule_time=env.get("SOCIAL_SCHEDULE_TIME", "20:00"),
            per_platform_per_day=int(env.get("SOCIAL_PER_PLATFORM_PER_DAY", "1")),
            recent_days=int(env.get("SOCIAL_RECENT_DAYS", "30")),
            max_attempts=int(env.get("SOCIAL_MAX_ATTEMPTS", "3")),
            retry_base_seconds=int(env.get("SOCIAL_RETRY_BASE_SECONDS", "60")),
            request_timeout_seconds=int(env.get("SOCIAL_REQUEST_TIMEOUT_SECONDS", "30")),
            sqlite_path=env.get("SOCIAL_SQLITE_PATH", "social_state.db"),
            site_base=env.get("SOCIAL_SITE_BASE", "https://tw-meme.com"),
            distinct_across_platforms=env.get("SOCIAL_DISTINCT_ACROSS_PLATFORMS", "1") not in ("0", "false", "False"),
            require_meme_signal=env.get("SOCIAL_REQUIRE_MEME_SIGNAL", "1") not in ("0", "false", "False"),
            graph_version=env.get("META_GRAPH_VERSION", "v27.0"),
            threads_base_url=env.get("THREADS_API_BASE_URL", "https://graph.threads.com/v1.0"),
            graph_base_url=env.get("META_GRAPH_BASE_URL", "https://graph.facebook.com"),
        )


def credential_status(platform: str, env=None) -> dict:
    """Report credential names and missing names. Never returns values."""
    env = os.environ if env is None else env
    required = CREDENTIAL_NAMES[platform]
    present = [name for name in required if str(env.get(name, "")).strip()]
    missing = [name for name in required if name not in present]
    return {
        "platform": platform,
        "required": list(required),
        "present": present,
        "missing": missing,
        "complete": not missing,
        "required_permissions": list(REQUIRED_PERMISSIONS[platform]),
    }


def all_credential_status(env=None) -> dict:
    env = os.environ if env is None else env
    statuses = {p: credential_status(p, env) for p in CREDENTIAL_NAMES}
    return {
        "platforms": statuses,
        "all_complete": all(s["complete"] for s in statuses.values()),
        "live_ack_present": str(env.get("SOCIAL_LIVE_PUBLISH_ACK", "")).strip() == "YES_POST_TO_SOCIAL",
    }


def load_env_files(repo_root: Path, env=None) -> None:
    """Load local .env files without overriding existing environment.

    Local convention: scraper/.env holds NEON_DATABASE_URL. We only read the
    file for local runs; values are never logged.
    """
    env = os.environ if env is None else env
    candidates = [repo_root / ".env", repo_root / "scraper" / ".env"]
    for path in candidates:
        if not path.is_file():
            continue
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in env:
                env[key] = val


def local_now(settings: Settings, now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(settings.tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=settings.tz)
    return now.astimezone(settings.tz)
