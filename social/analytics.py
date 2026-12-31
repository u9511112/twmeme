"""Read-only weekly traffic stats: Meta Graph API, Threads API, Cloudflare GraphQL.

Run:
  doppler run --project twmeme --config prd -- .venv/bin/python -m social.analytics

Never prints token values. Per-platform errors are reported, not raised.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

GRAPH = "https://graph.facebook.com/v21.0"
THREADS_API = "https://graph.threads.com/v1.0"
CF_API = "https://api.cloudflare.com/client/v4"
TIMEOUT = 25


def _error_text(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
            err = payload.get("error") or {}
            if isinstance(err, dict) and err.get("message"):
                return f"HTTP {exc.code} #{err.get('code', '')}: {err['message'][:240]}"
            errors = payload.get("errors")
            if errors:
                return f"HTTP {exc.code}: {str(errors[0].get('message', ''))[:240]}"
        except Exception:
            pass
        return f"HTTP {exc.code}: {raw[:200]}"
    return f"{type(exc).__name__}: {str(exc)[:200]}"


def _url(url: str, params: dict, token: str | None = None) -> str:
    query = dict(params)
    if token is not None:
        query["access_token"] = token
    return f"{url}?{urllib.parse.urlencode(query)}"


def _get_json(url: str, *, token: str | None = None, data: dict | None = None) -> dict:
    headers = {"Accept": "application/json", "User-Agent": "TWmemeAnalytics/1.0"}
    body = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _summarize_insights(payload: dict) -> dict:
    result = {}
    for item in payload.get("data", []) or []:
        name = item.get("name")
        values = item.get("values") or []
        if name and values:
            result[name] = sum(int(v.get("value") or 0) for v in values)
        elif name:
            total = item.get("total_value")
            result[name] = (total or {}).get("value", 0)
    return result


def fetch_facebook(env, since: int, until: int) -> dict:
    page_id = env.get("FB_PAGE_ID", "")
    fb = env.get("FB_PAGE_ACCESS_TOKEN", "")
    if not page_id or not fb:
        return {"error": "missing FB_PAGE_ID / FB_PAGE_ACCESS_TOKEN"}
    # Resolve Page token from the System User token (same as publishing path).
    try:
        resolved = _get_json(
            _url(f"{GRAPH}/{page_id}", {"fields": "access_token"}, fb)
        )
        page_token = resolved.get("access_token") or fb
    except Exception as exc:  # noqa: BLE001
        return {"error": _error_text(exc)}
    out: dict = {}
    try:
        info = _get_json(_url(
            f"{GRAPH}/{page_id}",
            {"fields": "followers_count,fan_count"},
            page_token,
        ))
        out["followers_count"] = info.get("followers_count")
        out["fan_count"] = info.get("fan_count")
    except Exception as exc:  # noqa: BLE001
        out["followers_error"] = _error_text(exc)
    try:
        insights = _get_json(_url(
            f"{GRAPH}/{page_id}/insights",
            {
                "metric": "page_impressions_unique,page_post_engagements",
                "period": "day",
                "since": since,
                "until": until,
            },
            page_token,
        ))
        out["metrics"] = _summarize_insights(insights)
    except Exception as exc:  # noqa: BLE001
        out["insights_error"] = _error_text(exc)
    return out


def fetch_instagram(env, since: int, until: int) -> dict:
    ig_id = env.get("IG_USER_ID", "")
    token = env.get("IG_ACCESS_TOKEN", "")
    if not ig_id or not token:
        return {"error": "missing IG_USER_ID / IG_ACCESS_TOKEN"}
    base = env.get("IG_API_BASE_URL", "").rstrip("/") or GRAPH
    out: dict = {}
    try:
        info = _get_json(_url(
            f"{base}/{ig_id}",
            {"fields": "username,followers_count,follows_count,media_count"},
            token,
        ))
        for key in ("username", "followers_count", "follows_count", "media_count"):
            if key in info:
                out[key] = info[key]
    except Exception as exc:  # noqa: BLE001
        out["identity_error"] = _error_text(exc)
        return out
    try:
        insights = _get_json(_url(
            f"{base}/{ig_id}/insights",
            {"metric": "reach", "period": "day", "since": since, "until": until},
            token,
        ))
        out["metrics"] = _summarize_insights(insights)
    except Exception as exc:  # noqa: BLE001
        out["insights_error"] = _error_text(exc)
    return out


def fetch_threads(env, since: int, until: int) -> dict:
    uid = env.get("THREADS_USER_ID", "")
    token = env.get("THREADS_ACCESS_TOKEN", "")
    if not uid or not token:
        return {"error": "missing THREADS_USER_ID / THREADS_ACCESS_TOKEN"}
    out: dict = {}

    def insights(metric: str) -> dict:
        return _get_json(_url(
            f"{THREADS_API}/{uid}/threads_insights",
            {"metric": metric, "since": since, "until": until},
            token,
        ))

    try:
        info = _get_json(_url(
            f"{THREADS_API}/me", {"fields": "id,username"}, token,
        ))
        out["username"] = info.get("username")
        out["user_id"] = info.get("id")
    except Exception as exc:  # noqa: BLE001
        out["identity_error"] = _error_text(exc)
    try:
        out["metrics"] = _summarize_insights(
            insights("views,likes,replies,reposts,quotes")
        )
    except Exception as exc:  # noqa: BLE001
        out["insights_error"] = _error_text(exc)
    try:
        data = (insights("followers_count").get("data") or [])
        if data:
            total = (data[0].get("total_value") or {}).get("value")
            if total is None:
                values = data[0].get("values") or []
                total = values[-1].get("value") if values else 0
            out["followers_count"] = total
    except Exception as exc:  # noqa: BLE001
        out["followers_error"] = _error_text(exc)
    return out


CF_QUERY = """
query($zone: String!, $since: Date!, $until: Date!) {
  viewer {
    zones(filter: {zoneTag: $zone}) {
      httpRequests1dGroups(limit: 100, filter: {date_geq: $since, date_leq: $until}) {
        dimensions { date }
        sum { requests }
        uniq { uniques }
      }
    }
  }
}"""


def fetch_cloudflare(env, start_date: str, end_date: str) -> dict:
    token = env.get("CLOUDFLARE_API_TOKEN", "")
    if not token:
        return {"error": "missing CLOUDFLARE_API_TOKEN"}
    zone_id = env.get("CLOUDFLARE_ZONE_ID", "")
    try:
        if not zone_id:
            zones = _get_json(
                f"{CF_API}/zones?name=tw-meme.com", token=token,
            )
            results = zones.get("result") or []
            if not results:
                return {"error": "zone tw-meme.com not found for this token"}
            zone_id = results[0]["id"]
        payload = _get_json(
            f"{CF_API}/graphql",
            token=token,
            data={
                "query": CF_QUERY,
                "variables": {
                    "zone": zone_id, "since": start_date, "until": end_date,
                },
            },
        )
        if payload.get("errors"):
            msg = payload["errors"][0].get("message", "")
            return {"error": f"GraphQL: {msg[:240]}", "zone_id": zone_id}
        zones = (payload.get("data") or {}).get("viewer", {}).get("zones") or [{}]
        groups = zones[0].get("httpRequests1dGroups", [])
        return {
            "zone_id": zone_id,
            "zone": "tw-meme.com",
            "requests": sum(int((g.get("sum") or {}).get("requests") or 0) for g in groups),
            "uniques": sum(int((g.get("uniq") or {}).get("uniques") or 0) for g in groups),
            "daily": [
                {
                    "date": (g.get("dimensions") or {}).get("date"),
                    "requests": int((g.get("sum") or {}).get("requests") or 0),
                    "uniques": int((g.get("uniq") or {}).get("uniques") or 0),
                }
                for g in groups
            ],
        }
    except Exception as exc:  # noqa: BLE001
        result = {"error": _error_text(exc)}
        if zone_id:
            result["zone_id"] = zone_id
        return result


def collect_weekly_report(env=None, now: datetime | None = None, days: int = 7) -> dict:
    import os

    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    since_dt = now - timedelta(days=days)
    since = int(since_dt.timestamp())
    until = int(now.timestamp())
    return {
        "generated_at": now.isoformat(),
        "period": {
            "since": since_dt.date().isoformat(),
            "until": now.date().isoformat(),
        },
        "facebook": fetch_facebook(env, since, until),
        "instagram": fetch_instagram(env, since, until),
        "threads": fetch_threads(env, since, until),
        "web": fetch_cloudflare(
            env, since_dt.date().isoformat(), now.date().isoformat(),
        ),
    }


class TrafficAnalytics:
    """Backwards-compatible async wrapper."""

    def __init__(self, settings=None):
        self.settings = settings

    async def get_weekly_stats(self) -> dict:
        return collect_weekly_report()


def main() -> int:
    print(json.dumps(collect_weekly_report(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
