"""Human-readable and JSON summaries for queue state and run reports."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime

from .config import PLATFORM_LABELS, Settings, all_credential_status
from .models import STATUSES


def queue_summary(store) -> dict:
    posts = store.list_posts()
    by_platform: dict[str, dict] = defaultdict(lambda: {s: 0 for s in STATUSES})
    for post in posts:
        by_platform[post.platform][post.status] = by_platform[post.platform].get(post.status, 0) + 1
        by_platform[post.platform].setdefault("total", 0)
        by_platform[post.platform]["total"] += 1
    status_totals = Counter(p.status for p in posts)
    recent_failures = [
        {
            "id": p.id, "platform": p.platform, "meme_id": p.meme_id, "status": p.status,
            "attempts": p.attempts, "last_error": p.last_error,
        }
        for p in posts
        if p.status in ("failed", "verify_required") or p.last_error
    ]
    return {
        "total": len(posts),
        "by_status": {s: status_totals.get(s, 0) for s in STATUSES if status_totals.get(s, 0)},
        "by_platform": {k: dict(v) for k, v in sorted(by_platform.items())},
        "needs_attention": recent_failures,
    }


def post_brief(post) -> dict:
    return {
        "id": post.id,
        "platform": post.platform,
        "meme_id": post.meme_id,
        "run_date": post.run_date.isoformat(),
        "status": post.status,
        "score": round(post.score, 4),
        "attempts": post.attempts,
        "max_attempts": post.max_attempts,
        "next_attempt_at": post.next_attempt_at.isoformat() if post.next_attempt_at else None,
        "remote_post_id": post.remote_post_id,
        "remote_container_id": post.remote_container_id,
        "last_error": post.last_error,
        "missing_fields": post.missing_fields,
        "labels": post.labels,
        "title": post.meta.get("title"),
        "image_url": post.image_url,
        "target_url": post.target_url,
        "caption": post.caption,
        "reason": post.reason,
    }


def render_text(report: dict) -> str:
    """Compact text rendering; still shows every meaningful key."""
    lines: list[str] = []
    for key, value in report.items():
        if isinstance(value, dict):
            lines.append(f"{key}:")
            lines.extend(_render_nested(value, indent=2))
        elif isinstance(value, list):
            lines.append(f"{key}:")
            if not value:
                lines.append("  (empty)")
            for item in value:
                lines.append(f"  - {json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)}")
        else:
            lines.append(f"{key}: {value}")
    return "\n".join(lines)


def _render_nested(obj: dict, *, indent: int) -> list[str]:
    pad = " " * indent
    lines: list[str] = []
    for k, v in obj.items():
        if isinstance(v, dict):
            lines.append(f"{pad}{k}:")
            lines.extend(_render_nested(v, indent=indent + 2))
        elif isinstance(v, list):
            if not v:
                lines.append(f"{pad}{k}: []")
            else:
                lines.append(f"{pad}{k}:")
                for item in v:
                    if isinstance(item, dict):
                        lines.append(f"{pad}  - {json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)}")
                    else:
                        lines.append(f"{pad}  - {item}")
        else:
            lines.append(f"{pad}{k}: {v}")
    return lines


def render_json(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, default=str)


def print_report(report: dict, *, as_json: bool = False) -> None:
    print(render_json(report) if as_json else render_text(report))


def credential_report(env=None, settings: Settings | None = None) -> dict:
    statuses = all_credential_status(env)
    statuses["note"] = "Only variable names and presence are reported; values are never printed."
    statuses["safety"] = {
        "default_mode": "dry-run",
        "live_requires_flags": ["--live", "--ack-live"],
        "live_requires_env": (settings or Settings()).live_ack_env + "=" + (settings or Settings()).live_ack_value,
    }
    return statuses


def platform_label(platform: str) -> str:
    return PLATFORM_LABELS.get(platform, platform)


def summarize_selection(results: list[dict]) -> dict:
    return {
        "run_date": results[0]["run_date"] if results else None,
        "platforms": [
            {
                "platform": r["platform"],
                "chosen_meme_id": r.get("chosen_meme_id"),
                "chosen_source_platform": r.get("chosen_source_platform"),
                "score": r.get("score"),
                "reason": r.get("reason"),
                "missing_fields": r.get("missing_fields", []),
                "eligible_total": r.get("eligible_total", 0),
                "excluded": r.get("excluded", {}),
            }
            for r in results
        ],
    }
