"""Shared official-API client plumbing: transport, payload rendering, errors."""

from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from ..config import CREDENTIAL_NAMES, REQUIRED_PERMISSIONS, Settings
from ..models import CredentialMissing, PlatformError, PlatformRequest, PublishResult

USER_AGENT = "TWmemeSocialBot/0.1 (+https://tw-meme.com; manual dry-run pipeline)"


class HttpTransportError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(f"HTTP {status}: {message}")


class NetworkTransportError(Exception):
    def __init__(self, message: str, *, timeout: bool = False):
        self.timeout = timeout
        super().__init__(message)


class UrllibTransport:
    """Minimal stdlib transport so no extra dependency is required on Windows."""

    def post_form(self, url: str, data: dict, timeout: float) -> dict:
        encoded = urllib.parse.urlencode({k: v for k, v in data.items() if v is not None}).encode()
        req = urllib.request.Request(
            url, data=encoded, method="POST",
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            raise HttpTransportError(e.code, _safe_body(body)) from e
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
            raise NetworkTransportError(str(e), timeout=isinstance(e, (socket.timeout, TimeoutError))) from e
        except json.JSONDecodeError as e:
            raise NetworkTransportError("invalid JSON response from platform") from e

    def head(self, url: str, timeout: float) -> dict:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return {
                    "status": resp.status,
                    "content_type": (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower(),
                    "content_length": resp.headers.get("Content-Length"),
                }
        except urllib.error.HTTPError as e:
            raise HttpTransportError(e.code, "media HEAD failed") from e
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
            raise NetworkTransportError(str(e), timeout=isinstance(e, (socket.timeout, TimeoutError))) from e


def _safe_body(body: str) -> str:
    # Never echo tokens; strip anything that looks like a 32+ char token.
    if len(body) > 500:
        body = body[:500]
    import re
    return re.sub(r"[A-Za-z0-9_\-]{40,}", "<redacted>", body)


class PlatformClient:
    platform = "base"
    max_caption_len = 500
    media_max_bytes = 8 * 1024 * 1024
    allowed_content_types = ("image/jpeg", "image/png")

    def __init__(self, env=None, transport=None, settings: Settings | None = None):
        self.env = os.environ if env is None else env
        self.transport = transport or UrllibTransport()
        self.settings = settings or Settings.from_env(self.env)
        self.required_env = CREDENTIAL_NAMES[self.platform]
        self.required_permissions = REQUIRED_PERMISSIONS[self.platform]

    # ---- credentials -------------------------------------------------
    def credential_status(self) -> dict:
        present = [k for k in self.required_env if str(self.env.get(k, "")).strip()]
        missing = [k for k in self.required_env if k not in present]
        return {"platform": self.platform, "present": present, "missing": missing,
                "complete": not missing}

    def _cred(self, name: str) -> str:
        missing = [k for k in self.required_env if not str(self.env.get(k, "")).strip()]
        if missing:
            raise CredentialMissing(self.platform, missing)
        return str(self.env[name]).strip()

    # ---- hooks -------------------------------------------------------
    def validate_request(self, req: PlatformRequest) -> None:
        if not req.image_url.startswith(("https://", "http://")):
            raise PlatformError(f"{self.platform}: image_url must be public http(s)", code="invalid_media_url")
        if len(req.caption) > self.max_caption_len:
            raise PlatformError(
                f"{self.platform}: caption length {len(req.caption)} exceeds {self.max_caption_len}",
                code="caption_too_long",
            )

    def dry_run_payload(self, req: PlatformRequest) -> dict:
        """Render the exact API calls without secrets and without network."""
        raise NotImplementedError

    def preflight_media(self, req: PlatformRequest) -> dict:
        self.validate_request(req)
        timeout = self.settings.request_timeout_seconds
        try:
            info = self.transport.head(req.image_url, timeout)
        except HttpTransportError as e:
            raise self._map_http_error(e, step="preflight") from e
        except NetworkTransportError as e:
            raise PlatformError(f"{self.platform}: media preflight network error: {e}",
                                retryable=True, ambiguous=False, code="preflight_network") from e
        if info.get("status") != 200:
            raise PlatformError(f"{self.platform}: media preflight status {info.get('status')}",
                                status=info.get("status"), retryable=False, code="media_unavailable")
        ctype = info.get("content_type") or ""
        if ctype and ctype not in self.allowed_content_types:
            raise PlatformError(f"{self.platform}: unsupported media content-type {ctype}",
                                retryable=False, code="media_content_type")
        length = info.get("content_length")
        if length not in (None, ""):
            try:
                if int(length) > self.media_max_bytes:
                    raise PlatformError(
                        f"{self.platform}: media size {length} exceeds {self.media_max_bytes} bytes",
                        retryable=False, code="media_too_large",
                    )
            except ValueError:
                pass
        return {"status": info.get("status"), "content_type": ctype, "content_length": length}

    def publish(self, req: PlatformRequest, *, existing_container_id: str | None = None,
                on_container: Callable[[str], None] | None = None) -> PublishResult:
        raise NotImplementedError

    # ---- helpers -----------------------------------------------------
    def _map_http_error(self, e: HttpTransportError, *, step: str) -> PlatformError:
        msg = f"{self.platform} {step}: {e.message}"
        retryable = e.status == 429 or e.status >= 500
        return PlatformError(msg, status=e.status, retryable=retryable,
                             ambiguous=False, code=f"http_{e.status}")

    def _post_form(self, url: str, data: dict, *, step: str) -> dict:
        try:
            return self.transport.post_form(url, data, self.settings.request_timeout_seconds)
        except HttpTransportError as e:
            raise self._map_http_error(e, step=step) from e
        except NetworkTransportError as e:
            raise PlatformError(
                f"{self.platform} {step}: network error: {e}",
                retryable=True, ambiguous=True, code="network_error",
            ) from e
