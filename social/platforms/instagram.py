"""Instagram professional-account publishing client (Meta Graph API).

Docs checked 2026-12-27:
  https://developers.facebook.com/documentation/instagram-platform/content-publishing
  https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-container
  - POST /<IG_ID>/media        (image_url, caption)
  - GET  /<container-id>?fields=status_code,status
    status_code: IN_PROGRESS | FINISHED | ERROR | EXPIRED | PUBLISHED
    Only FINISHED may be published; wait about 30s, check about once/minute
    for up to 5 minutes.
  - POST /<IG_ID>/media_publish (creation_id)
  - Scopes (Facebook Login flow): instagram_basic, instagram_content_publish,
    pages_read_engagement (app user needs MANAGE or CREATE_CONTENT on the
    linked Page). Instagram Login flow (graph.instagram.com) uses
    instagram_business_basic, instagram_business_content_publish only; do not
    mix the two scope sets.
  - Image: JPEG only, <= 8 MB, public URL; aspect ratio 4:5 to 1.91:1;
    minimum width 320 px; actual image bytes determine dimensions when the
    database width/height is missing.
  - 100 posts / rolling 24h (guide; older reference says 50); our default 1/day.
"""

from __future__ import annotations

from ..models import PlatformError, PlatformRequest, PublishResult
from .base import PlatformClient


class InstagramClient(PlatformClient):
    platform = "instagram"
    max_caption_len = 2200
    media_max_bytes = 8 * 1024 * 1024
    allowed_content_types = ("image/jpeg",)
    min_width = 320
    min_aspect = 0.8   # 4:5
    max_aspect = 1.91  # 1.91:1

    def _api_root(self) -> str:
        # Optional override for Instagram Login (graph.instagram.com) deployments.
        override = str(self.env.get("IG_API_BASE_URL", "")).strip().rstrip("/")
        if override:
            return override
        version = self.settings.graph_version
        return f"{self.settings.graph_base_url.rstrip('/')}/{version}"

    def _endpoint(self, suffix: str) -> str:
        ig_user_id = self._cred("IG_USER_ID")
        return f"{self._api_root()}/{ig_user_id}/{suffix}"

    def validate_request(self, req: PlatformRequest) -> None:
        super().validate_request(req)
        path = req.image_url.split("?", 1)[0].lower()
        if not path.endswith((".jpg", ".jpeg")):
            raise PlatformError("instagram: official docs support JPEG images only",
                                retryable=False, code="invalid_media_format")

    def dry_run_payload(self, req: PlatformRequest) -> dict:
        self.validate_request(req)
        root = self._api_root()
        return {
            "platform": "instagram",
            "live": False,
            "calls": [
                {
                    "method": "POST",
                    "url": f"{root}/<IG_USER_ID>/media",
                    "form": {
                        "image_url": req.image_url,
                        "caption": req.caption,
                        "access_token": "<IG_ACCESS_TOKEN redacted>",
                    },
                },
                {
                    "method": "POST",
                    "url": f"{root}/<IG_USER_ID>/media_publish",
                    "form": {"creation_id": "<container id from call 1>",
                             "access_token": "<IG_ACCESS_TOKEN redacted>"},
                },
            ],
            "status_checks": [
                {
                    "method": "GET",
                    "url": f"{root}/<ig-container-id>",
                    "query": {"fields": "status_code,status",
                              "access_token": "<IG_ACCESS_TOKEN redacted>"},
                    "poll": {
                        "wait_after_create_seconds": self.settings.container_poll_initial_wait_seconds,
                        "poll_interval_seconds": self.settings.container_poll_interval_seconds,
                        "max_checks": self.settings.container_poll_max_checks,
                        "max_wait_seconds": self.settings.container_poll_timeout_seconds,
                        "publish_only_when": ["FINISHED"],
                        "published_handling": (
                            "PUBLISHED means the media was already published; do not call "
                            "media_publish again, mark verify_required for a human"
                        ),
                    },
                }
            ],
        }

    def _status(self, container_id: str, token: str) -> dict:
        info = self._get_json(
            f"{self._api_root()}/{container_id}",
            {"fields": "status_code,status", "access_token": token},
            step="container_status",
        )
        status = str(info.get("status_code") or "").upper()
        return {
            "status": status,
            "detail": info.get("status"),
            "raw_container": container_id,
        }

    def publish(self, req: PlatformRequest, *, existing_container_id: str | None = None,
                on_container=None) -> PublishResult:
        self.validate_request(req)
        token = self._cred("IG_ACCESS_TOKEN")
        container_id = existing_container_id
        if not container_id:
            try:
                created = self._post_form(
                    self._endpoint("media"),
                    {"image_url": req.image_url, "caption": req.caption, "access_token": token},
                    step="create_container",
                )
            except PlatformError as e:
                # A container by itself is not a published post; retrying create
                # cannot duplicate a post.
                e.ambiguous = False
                raise
            container_id = str(created.get("id") or "")
            if not container_id:
                raise PlatformError("instagram create_container: missing id in response",
                                    retryable=True, code="bad_response")
            if on_container:
                on_container(container_id)

        status, info = self._poll_container(lambda: self._status(container_id, token))
        if status == "PUBLISHED":
            # Never call media_publish again: the media already exists.
            raise PlatformError(
                f"instagram container {container_id} is already PUBLISHED; verify manually",
                retryable=False, ambiguous=True, code="container_already_published",
                container_status=status,
            )
        if status == "ERROR":
            detail = info.get("detail") or "container error"
            raise PlatformError(
                f"instagram container {container_id} failed: {detail}",
                retryable=True, reset_container=True, code="container_error",
                container_status=status,
            )
        if status == "EXPIRED":
            raise PlatformError(
                f"instagram container {container_id} expired before publish",
                retryable=True, reset_container=True, code="container_expired",
                container_status=status,
            )
        if status != "FINISHED":
            raise PlatformError(
                f"instagram container {container_id} not ready: status={status}",
                retryable=True, reset_container=False, code="container_not_ready",
                container_status=status,
            )
        published = self._post_publish_form(
            self._endpoint("media_publish"),
            {"creation_id": container_id, "access_token": token},
            step="publish",
        )
        remote_id = str(published.get("id") or "")
        if not remote_id:
            raise PlatformError("instagram publish: missing id in response",
                                retryable=True, ambiguous=True, code="bad_response")
        return PublishResult(remote_id=remote_id, container_id=container_id, raw=published)
