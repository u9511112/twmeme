"""Threads official API client (graph.threads.com/v1.0).

Docs checked 2026-12-26:
  https://developers.facebook.com/documentation/threads/posts.md
  - POST /{threads-user-id}/threads  (media_type=IMAGE, image_url, text)
  - POST /{threads-user-id}/threads_publish (creation_id)
  - scopes: threads_basic, threads_content_publish
  - JPEG/PNG image, <= 8 MB, width >= 320, aspect ratio <= 10:1
  - 250 API-published posts per rolling 24h per profile
"""

from __future__ import annotations

from ..models import PlatformError, PlatformRequest, PublishResult
from .base import PlatformClient


class ThreadsClient(PlatformClient):
    platform = "threads"
    max_caption_len = 500
    media_max_bytes = 8 * 1024 * 1024
    allowed_content_types = ("image/jpeg", "image/png")

    def _endpoint(self, suffix: str) -> str:
        base = self.settings.threads_base_url.rstrip("/")
        user_id = self._cred("THREADS_USER_ID")
        return f"{base}/{user_id}/{suffix}"

    def dry_run_payload(self, req: PlatformRequest) -> dict:
        self.validate_request(req)
        base = self.settings.threads_base_url.rstrip("/")
        return {
            "platform": "threads",
            "live": False,
            "calls": [
                {
                    "method": "POST",
                    "url": f"{base}/<THREADS_USER_ID>/threads",
                    "form": {
                        "media_type": "IMAGE",
                        "image_url": req.image_url,
                        "text": req.caption,
                        "access_token": "<THREADS_ACCESS_TOKEN redacted>",
                    },
                },
                {
                    "method": "POST",
                    "url": f"{base}/<THREADS_USER_ID>/threads_publish",
                    "form": {"creation_id": "<container id from call 1>",
                             "access_token": "<THREADS_ACCESS_TOKEN redacted>"},
                },
            ],
        }

    def publish(self, req: PlatformRequest, *, existing_container_id: str | None = None,
                on_container=None) -> PublishResult:
        self.validate_request(req)
        token = self._cred("THREADS_ACCESS_TOKEN")
        container_id = existing_container_id
        if not container_id:
            try:
                created = self._post_form(
                    self._endpoint("threads"),
                    {"media_type": "IMAGE", "image_url": req.image_url,
                     "text": req.caption, "access_token": token},
                    step="create_container",
                )
            except PlatformError as e:
                # Container creation alone cannot publish anything; safe to retry.
                e.ambiguous = False
                raise
            container_id = str(created.get("id") or "")
            if not container_id:
                raise PlatformError("threads create_container: missing id in response",
                                    retryable=True, code="bad_response")
            if on_container:
                on_container(container_id)
        published = self._post_form(
            self._endpoint("threads_publish"),
            {"creation_id": container_id, "access_token": token},
            step="publish",
        )
        remote_id = str(published.get("id") or "")
        if not remote_id:
            raise PlatformError("threads publish: missing id in response",
                                retryable=True, ambiguous=True, code="bad_response")
        return PublishResult(remote_id=remote_id, container_id=container_id, raw=published)
