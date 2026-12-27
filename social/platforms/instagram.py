"""Instagram professional-account publishing client (Meta Graph API).

Docs checked 2026-12-26:
  https://developers.facebook.com/documentation/instagram-platform/content-publishing
  - POST /<IG_ID>/media        (image_url, caption)
  - POST /<IG_ID>/media_publish (creation_id)
  - Scopes (Facebook Login flow): instagram_basic, instagram_content_publish
    (Instagram Login flow: instagram_business_basic, instagram_business_content_publish)
  - Image: JPEG only, public URL.
  - 50 posts / 24h (API reference) or 100 / 24h (guide); our default is 1/day.
"""

from __future__ import annotations

from ..models import PlatformError, PlatformRequest, PublishResult
from .base import PlatformClient


class InstagramClient(PlatformClient):
    platform = "instagram"
    max_caption_len = 2200
    media_max_bytes = 8 * 1024 * 1024
    allowed_content_types = ("image/jpeg",)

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
                e.ambiguous = False
                raise
            container_id = str(created.get("id") or "")
            if not container_id:
                raise PlatformError("instagram create_container: missing id in response",
                                    retryable=True, code="bad_response")
            if on_container:
                on_container(container_id)
        published = self._post_form(
            self._endpoint("media_publish"),
            {"creation_id": container_id, "access_token": token},
            step="publish",
        )
        remote_id = str(published.get("id") or "")
        if not remote_id:
            raise PlatformError("instagram publish: missing id in response",
                                retryable=True, ambiguous=True, code="bad_response")
        return PublishResult(remote_id=remote_id, container_id=container_id, raw=published)
