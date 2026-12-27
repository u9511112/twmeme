"""Read-only credential/account checks for Meta platforms.

Only GET requests are issued. Tokens stay in the request query string and are
never placed in the returned report. Publishing permissions that cannot be
verified with a read-only call are listed for manual App Dashboard checks.
"""

from __future__ import annotations

import os
from typing import Any

from .config import (
    CREDENTIAL_NAMES,
    RECOMMENDED_PERMISSIONS,
    Settings,
    instagram_login_flow,
    required_permissions_for,
)
from .platforms.base import (
    HttpTransportError,
    NetworkTransportError,
    UrllibTransport,
    _safe_body,
)


def _redact(text: str, token: str) -> str:
    text = str(text)
    if token:
        text = text.replace(token, "<redacted>")
    return _safe_body(text)


def _safe_get_json(transport, url: str, params: dict, timeout: float):
    import urllib.parse

    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    full = f"{url}?{query}" if query else url
    try:
        data = transport.get_json(full, timeout)
        return data if isinstance(data, dict) else {}, None
    except HttpTransportError as e:
        return None, {"kind": "http", "status": e.status, "message": e.message}
    except NetworkTransportError as e:
        return None, {"kind": "network", "message": str(e)}


def check_accounts_readonly(env=None, transport=None, settings: Settings | None = None) -> dict:
    env = os.environ if env is None else env
    settings = settings or Settings.from_env(env)
    transport = transport or UrllibTransport()
    timeout = settings.request_timeout_seconds
    graph_root = f"{settings.graph_base_url.rstrip('/')}/{settings.graph_version}"
    threads_root = settings.threads_base_url.rstrip("/")
    ig_root = str(env.get("IG_API_BASE_URL", "")).strip().rstrip("/") or graph_root

    report: dict[str, Any] = {
        "mode": "read-only",
        "note": "Only GET identity/quota checks are issued; token values are never reported.",
        "platforms": {},
        "all_credentials_present": {},
    }

    for platform in ("threads", "instagram", "facebook"):
        required_env = CREDENTIAL_NAMES[platform]
        missing = [n for n in required_env if not str(env.get(n, "")).strip()]
        entry: dict[str, Any] = {
            "platform": platform,
            "required_env": list(required_env),
            "required_permissions": list(required_permissions_for(platform, env)),
            "recommended_permissions": list(RECOMMENDED_PERMISSIONS[platform]),
            "live_scope_verification": (
                "scopes/publish permission cannot be fully confirmed by a read-only call; "
                "confirm in Meta App Dashboard token debugger before live"
            ),
        }
        if platform == "instagram":
            entry["login_flow"] = instagram_login_flow(env)
            entry["account_prerequisites"] = [
                "Instagram professional account linked to a Facebook Page",
                "App user can perform MANAGE or CREATE_CONTENT on the linked Page",
            ]
            if entry["login_flow"] == "instagram_login":
                entry["live_scope_verification"] += (
                    "; Instagram Login flow uses instagram_business_* scopes only"
                )
            else:
                entry["live_scope_verification"] += (
                    "; Facebook Login flow needs instagram_basic, instagram_content_publish, "
                    "and pages_read_engagement (do not mix instagram_business_* scopes)"
                )
        report["all_credentials_present"][platform] = not missing
        if missing:
            entry["status"] = "skipped_missing_credentials"
            entry["missing"] = missing
            report["platforms"][platform] = entry
            continue

        token = str(env[required_env[1]]).strip()
        identity: dict | None = None
        error: dict | None = None
        if platform == "threads":
            user_id = str(env["THREADS_USER_ID"]).strip()
            data, err = _safe_get_json(
                transport, f"{threads_root}/{user_id}",
                {"fields": "id,username", "access_token": token}, timeout,
            )
            if data is not None:
                identity = {"id": data.get("id"), "username": data.get("username")}
            error = err
        elif platform == "instagram":
            ig_id = str(env["IG_USER_ID"]).strip()
            data, err = _safe_get_json(
                transport, f"{ig_root}/{ig_id}",
                {"fields": "id,username,account_type", "access_token": token}, timeout,
            )
            if data is not None:
                identity = {
                    "id": data.get("id"),
                    "username": data.get("username"),
                    "account_type": data.get("account_type"),
                }
            error = err
            quota, quota_err = _safe_get_json(
                transport, f"{ig_root}/{ig_id}/content_publishing_limit",
                {"fields": "quota_usage,config", "access_token": token}, timeout,
            )
            if quota_err is not None:
                quota_err = dict(quota_err)
                if "message" in quota_err:
                    quota_err["message"] = _redact(quota_err["message"], token)
            entry["publishing_limit"] = (
                {"quota_usage": quota.get("quota_usage"), "config": quota.get("config")}
                if quota is not None else {"error": quota_err}
            )
        else:  # facebook
            page_id = str(env["FB_PAGE_ID"]).strip()
            data, err = _safe_get_json(
                transport, f"{graph_root}/{page_id}",
                {"fields": "id,name,category", "access_token": token}, timeout,
            )
            if data is not None:
                identity = {"id": data.get("id"), "name": data.get("name"),
                            "category": data.get("category")}
            error = err

        if error is not None:
            error = dict(error)
            if "message" in error:
                error["message"] = _redact(error["message"], token)
            entry["status"] = "check_failed"
            entry["error"] = error
        else:
            entry["status"] = "identity_ok"
            entry["identity"] = identity
        report["platforms"][platform] = entry

    report["checked_count"] = sum(
        1 for p in report["platforms"].values() if p["status"] == "identity_ok"
    )
    return report
