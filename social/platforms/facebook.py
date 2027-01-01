"""Facebook Page photo posting client (Meta Graph API).

Docs checked 2026-12-27:
  https://developers.facebook.com/documentation/pages-api/posts
  https://developers.facebook.com/docs/graph-api/reference/page/photos
  - POST /{page-id}/photos with url, caption, published=true (single step)
  - Permissions: pages_manage_posts, pages_read_engagement, pages_show_list
  - Uses a Page access token.
  - Photo files must not exceed 10 MB; caption is supported.
  - A timeout or 5xx on /photos is ambiguous (the photo may exist); never
    auto-retry: mark verify_required.
"""

from __future__ import annotations

from ..models import PlatformError, PlatformRequest, PublishResult
from .base import PlatformClient
from .base import HttpTransportError, NetworkTransportError


class FacebookPageClient(PlatformClient):
    platform = "facebook"
    max_caption_len = 5000  # keep social copy short even though Feed allows much longer
    media_max_bytes = 10 * 1024 * 1024
    allowed_content_types = ("image/jpeg", "image/png")
    min_width = 0
    min_aspect = None
    max_aspect = None

    def _endpoint(self, suffix: str) -> str:
        page_id = self._cred("FB_PAGE_ID")
        version = self.settings.graph_version
        return f"{self.settings.graph_base_url.rstrip('/')}/{version}/{page_id}/{suffix}"

    def _resolve_page_access_token(self) -> str:
        """Resolve the Page access token for POST /{page}/photos.

        FB_PAGE_ACCESS_TOKEN is often a System User token. POSTing /photos with a
        non-Page token fails with the deprecated `publish_actions` error, so the
        Page token is first resolved via GET /{page-id}?fields=access_token. The
        exchange is a read-only GET (safe to retry, never ambiguous): the photo
        POST has not happened yet. Only the /photos POST is ambiguity-prone.
        """
        token = self._cred("FB_PAGE_ACCESS_TOKEN")
        page_id = self._cred("FB_PAGE_ID")
        version = self.settings.graph_version
        url = (f"{self.settings.graph_base_url.rstrip('/')}/{version}/{page_id}"
               f"?fields=access_token&access_token={token}")
        try:
            data = self.transport.get_json(url, self.settings.request_timeout_seconds)
        except HttpTransportError as e:
            raise PlatformError(
                f"facebook publish: failed to resolve Page access token (HTTP {e.status})",
                status=e.status, retryable=True, ambiguous=False,
                code="page_token_resolve",
            ) from e
        except NetworkTransportError as e:
            raise PlatformError(
                f"facebook publish: failed to resolve Page access token: {e}",
                retryable=True, ambiguous=False, code="page_token_resolve",
            ) from e
        page_token = str((data or {}).get("access_token") or "").strip()
        if not page_token:
            raise PlatformError(
                "facebook publish: no Page access_token returned; "
                "grant the System User a role on the Page (pages_manage_posts)",
                retryable=False, ambiguous=False, code="page_token_missing",
            )
        return page_token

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
            "notes": [
                "single-step photo publish; no container polling",
                "5xx/timeout outcome is uncertain and requires manual verification",
            ],
        }

    def publish(self, req: PlatformRequest, *, existing_container_id: str | None = None,
                on_container=None) -> PublishResult:
        self.validate_request(req)
        token = self._resolve_page_access_token()
        url = self._endpoint("photos")
        data = {"url": req.image_url, "caption": req.caption,
                "published": "true", "access_token": token}
        try:
            result = self.transport.post_form(url, data, self.settings.request_timeout_seconds)
        except HttpTransportError as e:
            message = (e.message or "")
            if '"code":4' in message or '"code":17' in message or '"code":32' in message or '"code":613' in message:
                raise PlatformError(f"facebook publish: rate limited (HTTP {e.status})",
                                    status=e.status, retryable=True, ambiguous=False,
                                    code="rate_limited") from e
            if e.status == 429:
                raise PlatformError("facebook publish: HTTP 429", status=429,
                                    retryable=True, ambiguous=False, code="http_429") from e
            if e.status >= 500:
                raise PlatformError(
                    f"facebook publish: HTTP {e.status} (photo may exist; verify manually)",
                    status=e.status, retryable=True, ambiguous=True,
                    code=f"http_{e.status}",
                ) from e
            raise PlatformError(
                f"facebook publish: HTTP {e.status}: {message}",
                status=e.status, retryable=False, ambiguous=False,
                code=f"http_{e.status}",
            ) from e
        except NetworkTransportError as e:
            raise PlatformError(
                f"facebook publish: network error (photo may exist; verify manually): {e}",
                retryable=True, ambiguous=True, code="network_error",
            ) from e
        remote_id = str(result.get("post_id") or result.get("id") or "")
        if not remote_id:
            raise PlatformError("facebook publish: missing id in response",
                                retryable=True, ambiguous=True, code="bad_response")
        return PublishResult(remote_id=remote_id, container_id=None, raw=result)

    def post_comment(self, container_id: str, comment_text: str):
        """Post a comment on the published photo as the Page.

        Official docs (Pages API > Comments): POST /{page_post_id}/comments.
        Posting to /{page-id}/comments is rejected with Graph error #100
        ("Unsupported post request", subcode 33), which is why the first
        comment never appeared. The author becomes the Page when a Page
        access token is used; the token needs `pages_manage_engagement`
        (error #200 when missing). Returns the comment id.
        """
        version = self.settings.graph_version
        post_id = str(container_id or "").strip()
        if not post_id:
            raise PlatformError("facebook comment: missing post id", code="missing_post_id")
        url = f"{self.settings.graph_base_url.rstrip('/')}/{version}/{post_id}/comments"
        data = {
            "message": comment_text,
            "access_token": self._resolve_page_access_token(),
        }
        try:
            result = self.transport.post_form(url, data, self.settings.request_timeout_seconds)
            comment_id = str((result or {}).get("id") or "").strip()
            if not comment_id:
                raise PlatformError("facebook comment: missing id in response",
                                    retryable=True, code="bad_response")
            return comment_id
        except HttpTransportError as e:
            message = (e.message or "")
            if '"code":200' in message or "(#200)" in message:
                raise PlatformError(
                    "facebook comment: permission denied (#200); grant the System User "
                    "pages_manage_engagement and MODERATE page task",
                    status=e.status, retryable=False, ambiguous=False,
                    code="fb_comment_permission",
                ) from e
            if '"code":4' in message or '"code":17' in message or '"code":32' in message:
                raise PlatformError(f"facebook comment: rate limited (HTTP {e.status})",
                                    status=e.status, retryable=True, ambiguous=False,
                                    code="rate_limited") from e
            if e.status == 429:
                raise PlatformError(
                    f"facebook comment: HTTP 429", status=429,
                    retryable=True, ambiguous=False, code="http_429",
                ) from e
            if e.status >= 500:
                # 5xx may have created the comment; verify before retrying.
                raise PlatformError(
                    f"facebook comment: HTTP {e.status} (comment may exist; verify manually)",
                    status=e.status, retryable=True, ambiguous=True,
                    code=f"http_{e.status}",
                ) from e
            raise PlatformError(
                f"facebook comment: HTTP {e.status}: {message}",
                status=e.status, retryable=False, ambiguous=False,
                code=f"http_{e.status}",
            ) from e
        except NetworkTransportError as e:
            raise PlatformError(
                f"facebook comment: network error: {e}",
                retryable=True, ambiguous=True, code="network_error",
            ) from e
