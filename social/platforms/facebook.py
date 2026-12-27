"""Facebook Page photo posting client (Meta Graph API).

Docs checked 2026-12-26:
  https://developers.facebook.com/documentation/pages-api/posts
  https://developers.facebook.com/docs/graph-api/reference/page/photos
  - POST /{page-id}/photos with url and caption (message is deprecated; use caption)
  - Permissions: pages_manage_posts, pages_read_engagement, pages_show_list
  - Uses a Page access token.
"""

from __future__ import annotations

from ..models import PlatformError, PlatformRequest, PublishResult
from .base import PlatformClient


class FacebookPageClient(PlatformClient):
    platform = "facebook"
    max_caption_len = 5000  # keep social copy short even though Feed allows much longer
    media_max_bytes = 30 * 1024 * 1024
    allowed_content_types = ("image/jpeg", "image/png")

    def _endpoint(self, suffix: str) -> str:
        page_id = self._cred("FB_PAGE_ID")
        version = self.settings.graph_version
        return f"{self.settings.graph_base_url.rstrip('/')}/{version}/{page_id}/{suffix}"

    def dry_run_payload(self, req: PlatformRequest) -> dict:
        self.validate_request(req)
        version = self.settings.graph_version
        base = self.settings.graph_base_url.rstrip("/")
        return {
            "platform": "facebook",
            "live": False,
            "calls": [
                {
                    "method": "POST",
                    "url": f"{base}/{version}/<FB_PAGE_ID>/photos",
                    "form": {
                        "url": req.image_url,
                        "caption": req.caption,
                        "published": "true",
                        "access_token": "<FB_PAGE_ACCESS_TOKEN redacted>",
                    },
                }
            ],
        }

    def publish(self, req: PlatformRequest, *, existing_container_id: str | None = None,
                on_container=None) -> PublishResult:
        self.validate_request(req)
        token = self._cred("FB_PAGE_ACCESS_TOKEN")
        result = self._post_form(
            self._endpoint("photos"),
            {"url": req.image_url, "caption": req.caption,
             "published": "true", "access_token": token},
            step="publish",
        )
        remote_id = str(result.get("post_id") or result.get("id") or "")
        if not remote_id:
            raise PlatformError("facebook publish: missing id in response",
                                retryable=True, ambiguous=True, code="bad_response")
        return PublishResult(remote_id=remote_id, container_id=None, raw=result)
