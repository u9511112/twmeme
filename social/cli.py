"""Command line entry point for the TWmeme social posting pipeline.

Safety model:
  * Everything defaults to dry-run and touches no external API.
  * Real publishing requires BOTH `--live --ack-live` AND the environment
    variable SOCIAL_LIVE_PUBLISH_ACK=YES_POST_TO_SOCIAL.
  * Neon access is read-only (see social/neon_source.py).
  * Credential checks print variable names and presence only, never values.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from .authcheck import check_accounts_readonly
from .config import (
    DEFAULT_PLATFORMS,
    Settings,
    all_credential_status,
    authorization_plan,
    load_env_files,
    local_now,
)
from .models import STATUSES
from .neon_source import NeonReadOnlySource
from .platforms.base import verify_media_url
from .publisher import Publisher, approve_post, reject_post
from .scheduler import is_due, run_due
from .selector import select_for_day
from .store import QueueStore
from .summary import (
    credential_report,
    post_brief,
    print_report,
    queue_summary,
    render_json,
    render_text,
    summarize_selection,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SOCIAL_HOME = REPO_ROOT / "social"


def _parse_now(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError as e:
        raise ValueError(f"--now must be ISO datetime, got {value!r}") from e


def _platforms(value: str | None, settings: Settings) -> tuple[str, ...]:
    if not value:
        return settings.platforms
    items = tuple(p.strip().lower() for p in value.split(",") if p.strip())
    if not items:
        return settings.platforms
    unknown = [p for p in items if p not in DEFAULT_PLATFORMS]
    if unknown:
        raise ValueError(f"unknown platforms: {unknown}")
    return items


def _resolve_db(settings: Settings, db_arg: str | None) -> Path:
    raw = db_arg or settings.sqlite_path
    path = Path(raw)
    if not path.is_absolute():
        path = REPO_ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _live_requested(args) -> bool:
    return bool(getattr(args, "live", False))


def _assert_live_allowed(args, env, settings: Settings) -> None:
    if not _live_requested(args):
        return
    if not getattr(args, "ack_live", False):
        raise RuntimeError(
            "live publish blocked: pass BOTH --live and --ack-live "
            "(dry-run is the default and needs neither)"
        )
    expected = settings.live_ack_value
    if str(env.get(settings.live_ack_env, "")).strip() != expected:
        raise RuntimeError(
            f"live publish blocked: set environment variable {settings.live_ack_env}={expected}"
        )


def _effective_dry_run(args) -> bool:
    if _live_requested(args):
        return False
    return True


# ---- commands -------------------------------------------------------

def cmd_check_credentials(args, settings: Settings, env, store: QueueStore) -> int:
    report = credential_report(env, settings)
    print_report(report, as_json=args.json)
    return 0


def cmd_auth_plan(args, settings: Settings, env, store: QueueStore) -> int:
    report = authorization_plan()
    report["credentials"] = all_credential_status(env)
    print_report(report, as_json=args.json)
    return 0


def cmd_check_auth(args, settings: Settings, env, store: QueueStore) -> int:
    report = check_accounts_readonly(env=env, settings=settings)
    print_report(report, as_json=args.json)
    return 0 if report.get("checked_count", 0) == 3 else 0


def cmd_select(args, settings: Settings, env, store: QueueStore) -> int:
    now = local_now(settings, _parse_now(args.now))
    platforms = _platforms(args.platforms, settings)
    if args.recent_days is not None:
        settings.recent_days = args.recent_days
    source = NeonReadOnlySource()
    fetched = asyncio.run(source.fetch_candidates(settings.recent_days))
    media_validator = None
    if getattr(args, "verify_media", False):
        def media_validator(platform, candidate):
            return verify_media_url(
                platform, (candidate.cached_url or "").strip(), settings,
            )
    results = select_for_day(
        fetched.candidates, platforms, now=now, store=store, settings=settings,
        media_validator=media_validator,
    )
    report = {
        "run_date": now.date().isoformat(),
        "now": now.isoformat(),
        "dry_run_no_insert": bool(args.dry_run),
        "candidate_window": {
            "window": fetched.window,
            "recent_days": fetched.recent_days,
            "rows_returned": fetched.rows_returned,
            "rows_scanned_all_image_cached": fetched.rows_scanned_all_image_cached,
            "notes": fetched.notes,
        },
        "selection": [],
        "selected": [],
        "verify_media": bool(getattr(args, "verify_media", False)),
    }
    from .captions import build_caption
    from .models import SocialPost
    import uuid

    for res in results:
        item = res.to_dict()
        if res.chosen is not None:
            item["title"] = res.chosen.title
            item["image_url"] = (res.chosen.cached_url or "").strip()
            item["caption_preview"] = build_caption(res.chosen, res.platform, settings.site_base)
            if not args.dry_run:
                post = SocialPost(
                    id=f"sp_{uuid.uuid4().hex[:12]}",
                    platform=res.platform,
                    meme_id=res.chosen.id,
                    meme_phash=res.chosen.phash or "",
                    run_date=now.date(),
                    status="pending_review",
                    caption=item["caption_preview"],
                    image_url=item["image_url"],
                    target_url=f"{settings.site_base.rstrip('/')}/meme/{res.chosen.id}",
                    idempotency_key=f"{res.platform}:{res.chosen.id}",
                    score=res.score,
                    labels=res.labels,
                    missing_fields=res.missing_fields,
                    reason=res.reason,
                    scheduled_for=datetime.combine(now.date(), settings.schedule_clock, tzinfo=settings.tz),
                    max_attempts=settings.max_attempts,
                    meta={
                        "source_platform": res.chosen.platform,
                        "source_url": res.chosen.source_url,
                        "title": res.chosen.title,
                        "breakdown": res.breakdown,
                    },
                )
                inserted = store.add_post(post)
                item["queued_post_id"] = post.id if inserted else None
                item["inserted"] = inserted
                if inserted:
                    report["selected"].append({
                        "id": post.id, "platform": post.platform,
                        "meme_id": res.chosen.id, "source_platform": res.chosen.platform,
                        "title": res.chosen.title, "score": round(res.score, 4),
                        "status": post.status,
                    })
        report["selection"].append(item)
    if args.json:
        print(render_json(report))
    else:
        # Keep the text output digestible: summary + each selection block.
        print(f"run_date: {report['run_date']}  now: {report['now']}  dry_run_no_insert: {report['dry_run_no_insert']}")
        cw = report["candidate_window"]
        print(f"candidate_window: window={cw['window']} recent_days={cw['recent_days']} "
              f"rows_returned={cw['rows_returned']} scanned_all_image_cached={cw['rows_scanned_all_image_cached']}")
        for note in cw["notes"]:
            print(f"  note: {note}")
        for item in report["selection"]:
            print(f"- {item['platform']}: chosen={item.get('chosen_meme_id')} "
                  f"score={item.get('score')} reason={item.get('reason')}")
            for key in ("title", "image_url", "queued_post_id", "inserted"):
                if item.get(key) is not None:
                    print(f"    {key}: {item[key]}")
            if item.get("missing_fields"):
                print(f"    missing_fields: {', '.join(item['missing_fields'])}")
            if item.get("excluded"):
                print(f"    excluded: {json.dumps(item['excluded'], ensure_ascii=False, sort_keys=True)}")
            if item.get("caption_preview"):
                print("    caption_preview: " + item["caption_preview"].replace("\n", " | "))
            if item.get("media_verification"):
                print("    media_verification: " + json.dumps(
                    item["media_verification"], ensure_ascii=False, sort_keys=True,
                    default=str,
                ))
        if report["selected"]:
            print(f"inserted_pending_review: {len(report['selected'])}")
    return 0


def cmd_review_list(args, settings: Settings, env, store: QueueStore) -> int:
    posts = store.list_posts(platform=args.platform, status=args.status)
    report = {
        "count": len(posts),
        "filters": {"platform": args.platform, "status": args.status},
        "posts": [post_brief(p) for p in posts],
    }
    print_report(report, as_json=args.json)
    return 0


def cmd_review_approve(args, settings: Settings, env, store: QueueStore) -> int:
    post = approve_post(store, args.post_id, now=local_now(settings, _parse_now(args.now)))
    print_report({"action": "approve", "post": post_brief(post)}, as_json=args.json)
    return 0


def cmd_review_reject(args, settings: Settings, env, store: QueueStore) -> int:
    post = reject_post(store, args.post_id, reason=args.reason or "", now=local_now(settings, _parse_now(args.now)))
    print_report({"action": "reject", "post": post_brief(post)}, as_json=args.json)
    return 0


def _publish_report(args, settings: Settings, now, platforms, result) -> dict:
    return {
        "mode": "live" if _live_requested(args) else "dry-run",
        "now": local_now(settings, _parse_now(args.now)).isoformat(),
        "platforms": list(platforms),
        "results": result,
    }


def cmd_publish(args, settings: Settings, env, store: QueueStore) -> int:
    _assert_live_allowed(args, env, settings)
    now = local_now(settings, _parse_now(args.now))
    platforms = _platforms(args.platforms, settings)
    dry_run = _effective_dry_run(args)
    publisher = Publisher(store, settings, env=env)
    result = publisher.publish_due(
        platforms, now, dry_run=dry_run, verify_media=bool(getattr(args, "verify_media", False)),
    )
    report = _publish_report(args, settings, now, platforms, result)
    report["verify_media"] = bool(getattr(args, "verify_media", False))
    print_report(report, as_json=args.json)
    return 0


def cmd_run_due(args, settings: Settings, env, store: QueueStore) -> int:
    _assert_live_allowed(args, env, settings)
    now = local_now(settings, _parse_now(args.now))
    platforms = _platforms(args.platforms, settings)
    dry_run = _effective_dry_run(args)
    source = NeonReadOnlySource()
    publisher = Publisher(store, settings, env=env)
    report = asyncio.run(run_due(
        store, settings, source, now=now, dry_run=dry_run, force=args.force,
        auto_approve=args.auto_approve, platforms=platforms,
        publisher=publisher, skip_select=args.skip_select,
        verify_media=bool(getattr(args, "verify_media", False)),
    ))
    print_report(report, as_json=args.json)
    return 0


def cmd_summary(args, settings: Settings, env, store: QueueStore) -> int:
    due_now, current, target = is_due(settings, None)
    report = {
        "queue": queue_summary(store),
        "schedule": {
            "now": current.isoformat(),
            "scheduled_for": target.isoformat(),
            "due": due_now,
            "timezone": settings.tz_name,
            "schedule_time": settings.schedule_time,
            "per_platform_per_day": settings.per_platform_per_day,
        },
        "credentials": all_credential_status(env),
        "recent_runs": store.list_runs(limit=5),
    }
    print_report(report, as_json=args.json)
    return 0


# ---- parser ---------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS,
                        help="SQLite queue path (default: SOCIAL_SQLITE_PATH or social_state.db)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="emit JSON instead of text")

    parser = argparse.ArgumentParser(prog="python -m social.cli", description=__doc__)
    parser.add_argument("--db", default=None)
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check-credentials", parents=[common],
                       help="report required credential variable names and presence (never values)")
    p.set_defaults(func=cmd_check_credentials, needs_store=False)

    p = sub.add_parser("auth-plan", parents=[common],
                       help="pre-login official authorization checklist and required permissions")
    p.set_defaults(func=cmd_auth_plan, needs_store=False)

    p = sub.add_parser("check-auth", parents=[common],
                       help="read-only identity/quota check via GET when credentials exist")
    p.set_defaults(func=cmd_check_auth, needs_store=False)

    p = sub.add_parser("select", parents=[common], help="select daily candidates from read-only Neon")
    p.add_argument("--now", help="ISO datetime; default local now")
    p.add_argument("--platforms", help="comma list: threads,instagram,facebook")
    p.add_argument("--recent-days", type=int)
    p.add_argument("--verify-media", action="store_true",
                   help="GET each chosen image, verify format/size/dimensions; fall back if unusable")
    p.add_argument("--dry-run", action="store_true",
                   help="preview selection without inserting pending_review rows")
    p.set_defaults(func=cmd_select)

    review = sub.add_parser("review", help="review queued posts")
    review_sub = review.add_subparsers(dest="review_command", required=True)
    rl = review_sub.add_parser("list", parents=[common], help="list queued posts")
    rl.add_argument("--platform")
    rl.add_argument("--status", choices=STATUSES)
    rl.set_defaults(func=cmd_review_list)

    ra = review_sub.add_parser("approve", parents=[common], help="approve a pending_review post")
    ra.add_argument("post_id")
    ra.add_argument("--now")
    ra.set_defaults(func=cmd_review_approve)

    rr = review_sub.add_parser("reject", parents=[common], help="reject a pending_review/approved post")
    rr.add_argument("post_id")
    rr.add_argument("--reason")
    rr.add_argument("--now")
    rr.set_defaults(func=cmd_review_reject)

    p = sub.add_parser("publish", parents=[common], help="publish approved/due posts (dry-run by default)")
    p.add_argument("--now")
    p.add_argument("--platforms")
    p.add_argument("--dry-run", action="store_true", help="preview API payloads only (default)")
    p.add_argument("--verify-media", action="store_true",
                   help="also GET public images and validate format/size/dimensions (dry-run shows result)")
    p.add_argument("--live", action="store_true", help="real posting; requires --ack-live and env ack")
    p.add_argument("--ack-live", action="store_true", help="explicit confirmation for --live")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("run-due", parents=[common], help="one scheduler tick: select, queue, publish due")
    p.add_argument("--now")
    p.add_argument("--platforms")
    p.add_argument("--dry-run", action="store_true", help="preview publishing only (default)")
    p.add_argument("--verify-media", action="store_true",
                   help="verify chosen public images before queuing/previewing")
    p.add_argument("--live", action="store_true", help="real posting; requires --ack-live and env ack")
    p.add_argument("--ack-live", action="store_true", help="explicit confirmation for --live")
    p.add_argument("--force", action="store_true", help="ignore the schedule time gate")
    p.add_argument("--auto-approve", action="store_true",
                   help="newly selected posts skip manual review (explicit opt-in)")
    p.add_argument("--skip-select", action="store_true", help="only publish due rows")
    p.set_defaults(func=cmd_run_due)

    p = sub.add_parser("summary", parents=[common], help="queue, schedule, credential summary")
    p.set_defaults(func=cmd_summary)
    return parser


def main(argv: list[str] | None = None, *, env=None) -> int:
    load_env_files(REPO_ROOT, env)
    actual_env = os.environ if env is None else env
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env(actual_env)
        if _live_requested(args) and getattr(args, "dry_run", False):
            raise RuntimeError("--live and --dry-run are mutually exclusive")
        if getattr(args, "needs_store", True):
            db_path = _resolve_db(settings, getattr(args, "db", None))
            store = QueueStore(db_path)
        else:
            store = None
    except (ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        return int(args.func(args, settings, actual_env, store))
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
