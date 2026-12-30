"""Shared official-API client plumbing: transport, payload rendering, media checks, errors."""

from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from ..config import CREDENTIAL_NAMES, Settings, required_permissions_for
from ..models import (
    CredentialMissing,
    PlatformError,
    PlatformRequest,
    PublishResult,
)

USER_AGENT = "TWmemeSocialBot/0.2 (+https://tw-meme.com; reviewed posting pipeline)"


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

    def get_json(self, url: str, timeout: float) -> dict:
        req = urllib.request.Request(
            url, method="GET",
            headers={
                "User-Agent": USER_AGENT,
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

    def get_bytes(self, url: str, timeout: float, max_bytes: int = 16 * 1024 * 1024) -> dict:
        req = urllib.request.Request(
            url, method="GET",
            headers={"User-Agent": USER_AGENT, "Accept": "image/jpeg,image/png,*/*;q=0.5"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                clen = resp.headers.get("Content-Length")
                body = resp.read(max_bytes + 1)
                return {
                    "status": resp.status,
                    "content_type": ctype,
                    "content_length": clen,
                    "bytes": body[:max_bytes],
                    "truncated": len(body) > max_bytes,
                }
        except urllib.error.HTTPError as e:
            raise HttpTransportError(e.code, "media GET failed") from e
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
            raise NetworkTransportError(str(e), timeout=isinstance(e, (socket.timeout, TimeoutError))) from e


def _safe_body(body: str) -> str:
    # Never echo tokens; strip anything that looks like a 32+ char token or
    # an explicit access_token query/form field.
    if len(body) > 500:
        body = body[:500]
    body = re.sub(r"(?i)(access_token|input_token|token)=[^&\s\"']+", r"\1=<redacted>", body)
    return re.sub(r"[A-Za-z0-9_\-]{40,}", "<redacted>", body)


def image_dimensions(data: bytes) -> tuple[int, int, str] | None:
    """Parse JPEG/PNG dimensions from raw bytes (stdlib only)."""
    if not data:
        return None
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        if width > 0 and height > 0:
            return width, height, "png"
        return None
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 4 <= n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if i + 2 > n:
                break
            seg_len = int.from_bytes(data[i:i + 2], "big")
            if seg_len < 2:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    height = int.from_bytes(data[i + 3:i + 5], "big")
                    width = int.from_bytes(data[i + 5:i + 7], "big")
                    if width > 0 and height > 0:
                        return width, height, "jpeg"
                break
            i += seg_len
    return None


def sniff_image_type(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    return ""


class PlatformClient:
    platform = "base"
    max_caption_len = 500
    media_max_bytes = 8 * 1024 * 1024
    allowed_content_types = ("image/jpeg", "image/png")
    min_width = 320
    min_aspect = None
    max_aspect = None

    def __init__(self, env=None, transport=None, settings: Settings | None = None, sleep=None):
        self.env = os.environ if env is None else env
        self.transport = transport or UrllibTransport()
        self.settings = settings or Settings.from_env(self.env)
        self.sleep = sleep or time.sleep
        self.required_env = CREDENTIAL_NAMES[self.platform]
        self.required_permissions = required_permissions_for(self.platform, self.env)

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

    def validate_media_profile(self, *, content_type: str, width: int, height: int,
                               length: int) -> None:
        if content_type not in self.allowed_content_types:
            raise PlatformError(
                f"{self.platform}: unsupported media content-type {content_type}",
                retryable=False, code="media_content_type",
            )
        if length > self.media_max_bytes:
            raise PlatformError(
                f"{self.platform}: media size {length} exceeds {self.media_max_bytes} bytes",
                retryable=False, code="media_too_large",
            )
        if self.min_width and width < self.min_width:
            raise PlatformError(
                f"{self.platform}: image width {width} below minimum {self.min_width}",
                retryable=False, code="media_width_too_small",
            )
        if height <= 0:
            raise PlatformError(f"{self.platform}: invalid image height {height}",
                                retryable=False, code="invalid_image_dimensions")
        ratio = width / float(height)
        if self.min_aspect is not None and ratio < self.min_aspect:
            raise PlatformError(
                f"{self.platform}: aspect ratio {ratio:.3f} below {self.min_aspect}",
                retryable=False, code="media_aspect_ratio",
            )
        if self.max_aspect is not None and ratio > self.max_aspect:
            raise PlatformError(
                f"{self.platform}: aspect ratio {ratio:.3f} above {self.max_aspect}",
                retryable=False, code="media_aspect_ratio",
            )

    def preflight_media(self, req: PlatformRequest) -> dict:
        """Fetch public image bytes and verify format, size, dimensions and profile."""
        self.validate_request(req)
        timeout = self.settings.request_timeout_seconds
        try:
            raw = self.transport.get_bytes(req.image_url, timeout, self.media_max_bytes + 1)
        except HttpTransportError as e:
            raise self._map_http_error(e, step="preflight") from e
        except NetworkTransportError as e:
            raise PlatformError(f"{self.platform}: media preflight network error: {e}",
                                retryable=True, ambiguous=False, code="preflight_network") from e
        status = raw.get("status")
        if status != 200:
            raise PlatformError(f"{self.platform}: media preflight status {status}",
                                status=status, retryable=False, code="media_unavailable")
        body = raw.get("bytes") or b""
        if raw.get("truncated") or len(body) > self.media_max_bytes:
            raise PlatformError(
                f"{self.platform}: media size exceeds {self.media_max_bytes} bytes",
                retryable=False, code="media_too_large",
            )
        header_type = (raw.get("content_type") or "").lower()
        actual_type = sniff_image_type(body)
        if not actual_type:
            raise PlatformError(
                f"{self.platform}: media is not a JPEG/PNG image (header={header_type or 'unknown'})",
                retryable=False, code="invalid_image",
            )
        if header_type and header_type not in ("application/octet-stream", "binary/octet-stream") \
                and header_type != actual_type:
            raise PlatformError(
                f"{self.platform}: media content-type {header_type} does not match bytes {actual_type}",
                retryable=False, code="media_content_type",
            )
        dims = image_dimensions(body)
        if dims is None:
            raise PlatformError(f"{self.platform}: cannot parse image dimensions",
                                retryable=False, code="invalid_image_dimensions")
        width, height, fmt = dims
        self.validate_media_profile(content_type=actual_type, width=width, height=height,
                                    length=len(body))
        return {
            "status": status,
            "content_type": actual_type,
            "header_content_type": header_type,
            "content_length": len(body),
            "width": width,
            "height": height,
            "format": fmt,
            "aspect_ratio": round(width / float(height), 4),
        }

    def publish(self, req: PlatformRequest, *, existing_container_id: str | None = None,
                on_container: Callable[[str], None] | None = None) -> PublishResult:
        raise NotImplementedError

    # ---- helpers -----------------------------------------------------
    def _map_http_error(self, e: HttpTransportError, *, step: str) -> PlatformError:
        msg = f"{self.platform} {step}: {e.message}"
        lowered = (e.message or "").lower()
        if "2207027" in lowered or "media not ready" in lowered or "not ready" in lowered:
            return PlatformError(msg, status=e.status, retryable=True,
                                 ambiguous=False, code="media_not_ready")
        if re.search(r'"code"\s*:\s*(4|17|32|613)\b', e.message or ""):
            return PlatformError(msg, status=e.status, retryable=True,
                                 ambiguous=False, code="rate_limited")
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

    def _post_publish_form(self, url: str, data: dict, *, step: str) -> dict:
        """POST a publish step where a 5xx/network error may have published already."""
        try:
            return self.transport.post_form(url, data, self.settings.request_timeout_seconds)
        except HttpTransportError as e:
            if re.search(r'"code"\s*:\s*(4|17|32|613)\b', e.message or ""):
                raise PlatformError(f"{self.platform} {step}: rate limited",
                                    status=e.status, retryable=True, ambiguous=False,
                                    code="rate_limited") from e
            if "2207027" in (e.message or "") or "not ready" in (e.message or "").lower():
                raise PlatformError(f"{self.platform} {step}: media not ready",
                                    status=e.status, retryable=True, ambiguous=False,
                                    code="media_not_ready") from e
            if e.status == 429:
                raise PlatformError(f"{self.platform} {step}: HTTP 429",
                                    status=429, retryable=True, ambiguous=False,
                                    code="http_429") from e
            if e.status >= 500:
                raise PlatformError(f"{self.platform} {step}: HTTP {e.status} (outcome uncertain)",
                                    status=e.status, retryable=True, ambiguous=True,
                                    code=f"http_{e.status}") from e
            raise PlatformError(f"{self.platform} {step}: HTTP {e.status}: {e.message}",
                                status=e.status, retryable=False, ambiguous=False,
                                code=f"http_{e.status}") from e
        except NetworkTransportError as e:
            raise PlatformError(
                f"{self.platform} {step}: network error (outcome uncertain): {e}",
                retryable=True, ambiguous=True, code="network_error",
            ) from e

    def _get_json(self, url: str, params: dict, *, step: str) -> dict:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        full = f"{url}?{query}" if query else url
        try:
            result = self.transport.get_json(full, self.settings.request_timeout_seconds)
        except HttpTransportError as e:
            raise self._map_http_error(e, step=step) from e
        except NetworkTransportError as e:
            raise PlatformError(
                f"{self.platform} {step}: network error: {e}",
                retryable=True, ambiguous=False, code="network_error",
            ) from e
        return result if isinstance(result, dict) else {}

    def _poll_container(self, fetch_status: Callable[[], dict]) -> tuple[str, dict]:
        """Poll container status; only FINISHED (or PUBLISHED) stops early.

        Meta guidance: wait about 30 seconds after creating a container, then
        query status about once per minute for no more than 5 minutes.
        """
        initial_wait = max(0.0, float(self.settings.container_poll_initial_wait_seconds))
        interval = max(0.0, float(self.settings.container_poll_interval_seconds))
        timeout = max(0.0, float(self.settings.container_poll_timeout_seconds))
        checks = max(1, int(self.settings.container_poll_max_checks))
        last_info: dict = {}
        last_status = "UNKNOWN"
        elapsed = 0.0
        wait = initial_wait
        for i in range(checks):
            if wait > 0:
                sleep_for = wait
                if timeout > 0:
                    sleep_for = min(sleep_for, max(0.0, timeout - elapsed))
                if sleep_for > 0:
                    self.sleep(sleep_for)
                    elapsed += sleep_for
            info = fetch_status() or {}
            last_info = info
            status = str(info.get("status") or info.get("status_code") or "").upper()
            if status:
                last_status = status
            if status in ("FINISHED", "PUBLISHED", "ERROR", "EXPIRED"):
                return status, info
            if i < checks - 1:
                if timeout > 0 and elapsed >= timeout:
                    break
                wait = interval
                if timeout > 0 and elapsed + wait > timeout:
                    break
        return last_status, last_info


def verify_media_url(platform: str, image_url: str, settings: Settings, transport=None) -> dict:
    """Read-only public image verification for selection (no credentials needed)."""
    from . import build_client

    client = build_client(platform, env={}, transport=transport, settings=settings)
    req = PlatformRequest(
        platform=platform, image_url=image_url, caption="", target_url="",
        meme_id="", idempotency_key="",
    )
    try:
        info = client.preflight_media(req)
        return {"ok": True, **info, "checked_by": "GET bytes + magic + dimensions + profile"}
    except PlatformError as e:
        return {"ok": False, "error": str(e), "code": e.code, "retryable": e.retryable}


def make_test_media(width: int = 800, height: int = 600, fmt: str = "jpeg") -> bytes:
    """Small synthetic header bytes that pass image_dimensions() (for tests)."""
    if fmt == "png":
        return (
            b"\x89PNG\r\n\x1a\n"
            + b"\x00\x00\x00\rIHDR"
            + int(width).to_bytes(4, "big")
            + int(height).to_bytes(4, "big")
            + b"\x08\x06\x00\x00\x00"
            + b"\x00\x00\x00\x00"
        )
    # JPEG: SOI + APP0 + SOF0 (height, width) + EOI.
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = (
        b"\xff\xc0\x00\x11\x08"
        + int(height).to_bytes(2, "big")
        + int(width).to_bytes(2, "big")
        + b"\x03\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    )
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"
