"""Threads official API client (graph.threads.com/v1.0).

Docs checked 2026-12-27:
  https://developers.facebook.com/documentation/threads/posts
  https://developers.facebook.com/documentation/threads/troubleshooting
  - POST /{threads-user-id}/threads  (media_type=IMAGE, image_url, text)
  - GET  /{threads-container-id}?fields=status,error_message
    status: IN_PROGRESS | FINISHED | ERROR | EXPIRED | PUBLISHED
    Only FINISHED (or PUBLISHED idempotent retrieval) may proceed to publish.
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
    min_width = 320
    min_aspect = 0.1
    max_aspect = 10.0

    def _base(self) -> str:
        return self.settings.threads_base_url.rstrip("/")

    def _endpoint(self, suffix: str) -> str:
        base = self._base()
        user_id = self._cred("THREADS_USER_ID")
        return f"{base}/{user_id}/{suffix}"

    def dry_run_payload(self, req: PlatformRequest) -> dict:
        self.validate_request(req)
        base = self._base()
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
            "status_checks": [
                {
                    "method": "GET",
                    "url": f"{base}/<threads-container-id>",
                    "query": {"fields": "status,error_message",
                              "access_token": "<THREADS_ACCESS_TOKEN redacted>"},
                    "poll": {
                        "wait_after_create_seconds": self.settings.container_poll_initial_wait_seconds,
                        "poll_interval_seconds": self.settings.container_poll_interval_seconds,
                        "max_checks": self.settings.container_poll_max_checks,
                        "max_wait_seconds": self.settings.container_poll_timeout_seconds,
                        "publish_only_when": ["FINISHED"],
                        "published_handling": (
                            "PUBLISHED means already posted; threads_publish with the same "
                            "creation_id returns the existing post ID without a duplicate"
                        ),
                    },
                }
            ],
        }

    def _status(self, container_id: str, token: str) -> dict:
        info = self._get_json(
            f"{self._base()}/{container_id}",
            {"fields": "status,error_message", "access_token": token},
            step="container_status",
        )
        status = str(info.get("status") or "").upper()
        return {
            "status": status,
            "error_message": info.get("error_message"),
            "raw_container": container_id,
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

        status, info = self._poll_container(lambda: self._status(container_id, token))
        if status == "ERROR":
            detail = info.get("error_message") or "container error"
            raise PlatformError(
                f"threads container {container_id} failed: {detail}",
                retryable=True, reset_container=True, code="container_error",
                container_status=status,
            )
        if status == "EXPIRED":
            raise PlatformError(
                f"threads container {container_id} expired before publish",
                retryable=True, reset_container=True, code="container_expired",
                container_status=status,
            )
        if status not in ("FINISHED", "PUBLISHED"):
            raise PlatformError(
                f"threads container {container_id} not ready: status={status}",
                retryable=True, reset_container=False, code="container_not_ready",
                container_status=status,
            )
        # FINISHED: publish now. PUBLISHED: per official troubleshooting docs the
        # same creation_id returns the existing post ID without duplicating.
        published = self._post_publish_form(
            self._endpoint("threads_publish"),
            {"creation_id": container_id, "access_token": token},
            step="publish",
        )
        remote_id = str(published.get("id") or "")
        if not remote_id:
            raise PlatformError("threads publish: missing id in response",
                                retryable=True, ambiguous=True, code="bad_response")
        return PublishResult(remote_id=remote_id, container_id=container_id, raw=published)
