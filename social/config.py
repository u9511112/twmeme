"""Configuration, credential-name checks, and authorization plan (no secret values)."""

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

# Official API docs (re-checked 2026-12-27):
# - Threads posts: https://developers.facebook.com/documentation/threads/posts
# - Threads troubleshooting/status: https://developers.facebook.com/documentation/threads/troubleshooting
# - Instagram content publishing: https://developers.facebook.com/documentation/instagram-platform/content-publishing
# - Instagram container status: https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-container
# - Facebook Page posts/photos: https://developers.facebook.com/documentation/pages-api/posts
# - Graph API changelog (v27.0 is latest): https://developers.facebook.com/docs/graph-api/changelog
CREDENTIAL_NAMES = {
    "threads": ("THREADS_USER_ID", "THREADS_ACCESS_TOKEN"),
    "instagram": ("IG_USER_ID", "IG_ACCESS_TOKEN"),
    "facebook": ("FB_PAGE_ID", "FB_PAGE_ACCESS_TOKEN"),
}

REQUIRED_PERMISSIONS = {
    "threads": ("threads_basic", "threads_content_publish"),
    # Facebook Login flow (graph.facebook.com) with a Page access token linked
    # to the Instagram professional account. Creating a media container also
    # requires pages_read_engagement. Instagram Login flow
    # (graph.instagram.com) uses instagram_business_basic and
    # instagram_business_content_publish with an Instagram User access token;
    # do not mix the two scope sets.
    "instagram": ("instagram_basic", "instagram_content_publish", "pages_read_engagement"),
    "facebook": ("pages_manage_posts", "pages_read_engagement", "pages_show_list"),
}

RECOMMENDED_PERMISSIONS = {
    "threads": (),
    "instagram": (),
    "facebook": ("pages_manage_engagement",),
}

INSTAGRAM_LOGIN_BASE_URL = "https://graph.instagram.com"
INSTAGRAM_LOGIN_SCOPES = (
    "instagram_business_basic",
    "instagram_business_content_publish",
)


def instagram_login_flow(env=None) -> str:
    """Return 'instagram_login' only when IG_API_BASE_URL points to it."""
    env = os.environ if env is None else env
    base = str(env.get("IG_API_BASE_URL", "")).strip().rstrip("/").lower()
    if base.startswith(INSTAGRAM_LOGIN_BASE_URL):
        return "instagram_login"
    return "facebook_login"


def required_permissions_for(platform: str, env=None) -> tuple[str, ...]:
    """Effective permissions for the selected login flow (never mixed)."""
    if platform == "instagram" and instagram_login_flow(env) == "instagram_login":
        return INSTAGRAM_LOGIN_SCOPES
    return REQUIRED_PERMISSIONS[platform]

# Final pre-login authorization checklist. Values are env variable *names* only.
AUTHORIZATION_GUIDE = {
    "threads": {
        "env": ["THREADS_USER_ID", "THREADS_ACCESS_TOKEN"],
        "token_type": "Threads user access token",
        "login_flow": "Threads API login (Meta app with Threads use case)",
        "api_base": "https://graph.threads.com/v1.0",
        "host": "graph.threads.com",
        "required_scopes": list(REQUIRED_PERMISSIONS["threads"]),
        "recommended_scopes": [],
        "publishing_limits": "250 API-published posts per rolling 24h per profile; default here 1/day",
        "media_limits": "JPEG/PNG; <=8 MB; width >= 320 px; aspect ratio <= 10:1; public URL",
        "container_status": "GET /{threads-container-id}?fields=status,error_message -> IN_PROGRESS|FINISHED|ERROR|EXPIRED|PUBLISHED; publish only when FINISHED; wait about 30s; query at most about once per minute for <=5min",
        "pre_login_steps": [
            "Create/confirm Meta app with Threads API use case and the official Threads account.",
            "Add threads_basic and threads_content_publish; request Advanced Access for threads_content_publish before posting for non-testers.",
            "Add the target Threads account as tester while in development mode.",
            "Obtain user id and long-lived user access token; store only in Doppler/env, never in repo.",
            "Run scripts/social/check-auth.ps1 (read-only identity/permission check) before enabling live.",
        ],
        "docs": [
            "https://developers.facebook.com/documentation/threads/posts",
            "https://developers.facebook.com/documentation/threads/troubleshooting",
            "https://developers.facebook.com/documentation/threads/reference/publishing.md",
        ],
    },
    "instagram": {
        "env": ["IG_USER_ID", "IG_ACCESS_TOKEN"],
        "token_type": "Page access token linked to the Instagram professional account (Facebook Login flow)",
        "login_flow": "Facebook Login for Business (default graph.facebook.com); set IG_API_BASE_URL=https://graph.instagram.com only for Instagram Login flow",
        "api_base": "https://graph.facebook.com/v27.0",
        "host": "graph.facebook.com",
        "required_scopes": list(REQUIRED_PERMISSIONS["instagram"]),
        "recommended_scopes": list(RECOMMENDED_PERMISSIONS["instagram"]),
        "alternative_login_flow": {
            "api_base": "https://graph.instagram.com/v27.0",
            "token_type": "Instagram User access token",
            "required_scopes": list(INSTAGRAM_LOGIN_SCOPES),
            "note": "Use only with IG_API_BASE_URL=https://graph.instagram.com; do not mix with Facebook Login scopes.",
        },
        "publishing_limits": "Guide: 100 API-published posts per rolling 24h; default here 1/day",
        "media_limits": "JPEG only (no MPO/JPS); <= 8 MB; aspect ratio 4:5 to 1.91:1; minimum width 320 px (wider than 1440 px is scaled down); public URL; actual image bytes determine format/dimensions when DB width/height is missing",
        "container_status": "GET /{ig-container-id}?fields=status_code,status -> IN_PROGRESS|FINISHED|ERROR|EXPIRED|PUBLISHED; publish only when FINISHED; wait about 30s, then query about once per minute for <=5min; retry attempt after 400 subcode 2207027 or check status",
        "account_prerequisites": [
            "Target must be an Instagram professional account linked to a Facebook Page.",
            "The app user must be able to perform the MANAGE or CREATE_CONTENT task on that linked Page.",
            "Complete Page Publishing Authorization (PPA) for the Page if required.",
        ],
        "pre_login_steps": [
            "Confirm target is an Instagram professional account linked to a Facebook Page; confirm the app user has MANAGE or CREATE_CONTENT on that Page.",
            "Complete Page Publishing Authorization (PPA) for the Page if required.",
            "Create/confirm Meta app with Instagram Graph API and Facebook Login for Business (or Instagram Login); add target Page/IG account roles for development.",
            "Add instagram_basic, instagram_content_publish and pages_read_engagement (Facebook Login flow); request Advanced Access before posting for non-testers.",
            "Do not mix Instagram Login scopes (instagram_business_basic, instagram_business_content_publish) into the Facebook Login flow. Only when IG_API_BASE_URL=https://graph.instagram.com, use the Instagram Login scopes instead of the Facebook Login scopes.",
            "Obtain IG professional account id and Page access token; store only in Doppler/env, never in repo.",
            "Run scripts/social/check-auth.ps1 (read-only) before enabling live.",
        ],
        "docs": [
            "https://developers.facebook.com/documentation/instagram-platform/content-publishing",
            "https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-container",
            "https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media",
        ],
    },
    "facebook": {
        "env": ["FB_PAGE_ID", "FB_PAGE_ACCESS_TOKEN"],
        "token_type": "Facebook Page access token",
        "login_flow": "Facebook Login for Business with Page management permissions",
        "api_base": "https://graph.facebook.com/v27.0",
        "host": "graph.facebook.com",
        "required_scopes": list(REQUIRED_PERMISSIONS["facebook"]),
        "recommended_scopes": list(RECOMMENDED_PERMISSIONS["facebook"]),
        "publishing_limits": "Page posts: use POST /{page-id}/photos with url, caption, published=true; schedule only via /feed if ever needed",
        "media_limits": "Page photo via public url; JPEG/PNG; files must not exceed 10 MB (local preflight guard 10 MB); caption supported; PNG over 1 MB may look pixelated",
        "container_status": "Single-step /photos publish (no container); ambiguous network/timeout results require manual verification and are not auto-retried",
        "pre_login_steps": [
            "Confirm target is a Facebook Page and the app user can perform CREATE_CONTENT/MANAGE tasks on it.",
            "Create/confirm Meta app with Facebook Login for Business and Pages API use case.",
            "Add pages_manage_posts, pages_read_engagement, pages_show_list (and pages_manage_engagement if needed); request Advanced Access before posting for non-app-role users.",
            "Obtain Page id and Page access token (long-lived); store only in Doppler/env, never in repo.",
            "Run scripts/social/check-auth.ps1 (read-only) before enabling live.",
        ],
        "docs": [
            "https://developers.facebook.com/documentation/pages-api/posts",
            "https://developers.facebook.com/docs/graph-api/reference/page/photos",
        ],
    },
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
    exclude_low_meme_format: bool = True
    container_poll_initial_wait_seconds: float = 30.0
    container_poll_interval_seconds: float = 60.0
    container_poll_max_checks: int = 5
    container_poll_timeout_seconds: float = 300.0
    publishing_stale_seconds: int = 900
    media_get_max_bytes: int = 16 * 1024 * 1024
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
            exclude_low_meme_format=env.get("SOCIAL_EXCLUDE_LOW_MEME_FORMAT", "1") not in ("0", "false", "False"),
            container_poll_initial_wait_seconds=float(env.get("SOCIAL_CONTAINER_POLL_INITIAL_WAIT_SECONDS", "30")),
            container_poll_interval_seconds=float(env.get("SOCIAL_CONTAINER_POLL_INTERVAL_SECONDS", "60")),
            container_poll_max_checks=int(env.get("SOCIAL_CONTAINER_POLL_MAX_CHECKS", "5")),
            container_poll_timeout_seconds=float(env.get("SOCIAL_CONTAINER_POLL_TIMEOUT_SECONDS", "300")),
            publishing_stale_seconds=int(env.get("SOCIAL_PUBLISHING_STALE_SECONDS", "900")),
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
    guide = AUTHORIZATION_GUIDE[platform]
    return {
        "platform": platform,
        "required": list(required),
        "present": present,
        "missing": missing,
        "complete": not missing,
        "required_permissions": required_permissions_for(platform, env),
        "recommended_permissions": list(RECOMMENDED_PERMISSIONS[platform]),
        "login_flow": guide["login_flow"],
        **({"active_login_flow": instagram_login_flow(env)} if platform == "instagram" else {}),
        "token_type": guide["token_type"],
        "api_base": guide["api_base"],
        "docs": list(guide["docs"]),
    }


def all_credential_status(env=None) -> dict:
    env = os.environ if env is None else env
    statuses = {p: credential_status(p, env) for p in CREDENTIAL_NAMES}
    return {
        "platforms": statuses,
        "all_complete": all(s["complete"] for s in statuses.values()),
        "live_ack_present": str(env.get("SOCIAL_LIVE_PUBLISH_ACK", "")).strip() == "YES_POST_TO_SOCIAL",
    }


def authorization_plan() -> dict:
    """Static, non-secret pre-login authorization checklist for all platforms."""
    return {
        "credentials_found": "only presence/names reported; values never logged",
        "platforms": AUTHORIZATION_GUIDE,
        "safety_checks_before_live": [
            "Run `check-credentials --json`: all three platforms complete=true and live_ack_present=true.",
            "Run `check-auth --read-only` after credentials exist: verifies account identity, token type, scopes/permissions via read-only API calls only.",
            "Run `publish --dry-run --verify-media`: previews payloads and validates public image HEAD/GET without posting.",
            "Confirm a human reviewed at least one `pending_review` item and SQLite queue path is not shared with tests.",
            "Only then set SOCIAL_LIVE_PUBLISH_ACK=YES_POST_TO_SOCIAL and run `publish --live --ack-live` deliberately.",
        ],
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
