"""Daily schedule entry point: select -> review queue -> publish due."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from .captions import build_caption
from .config import Settings, local_now
from .models import PlatformError, PlatformRequest, SocialPost
from .publisher import Publisher, approve_post
from .selector import select_for_day
from .summary import post_brief
from .taxonomy import classify


def PlatformRequestFor(candidate, platform: str) -> PlatformRequest:
    """Minimal request used for read-only media preflight during selection."""
    return PlatformRequest(
        platform=platform,
        image_url=(candidate.cached_url or "").strip(),
        caption="",
        target_url="",
        meme_id=candidate.id,
        idempotency_key=f"{platform}:{candidate.id}",
    )


def scheduled_for(settings: Settings, run_date) -> datetime:
    return datetime.combine(run_date, settings.schedule_clock, tzinfo=settings.tz)


def is_due(settings: Settings, now: datetime | None = None) -> tuple[bool, datetime, datetime]:
    """Return (due, local_now, scheduled_for) for the local run date."""
    current = local_now(settings, now)
    target = scheduled_for(settings, current.date())
    return current >= target, current, target


def _make_post(candidate, result, platform: str, run_date, settings: Settings,
               scheduled: datetime) -> SocialPost:
    labels = classify({
        "title": candidate.title,
        "ocr_text": candidate.ocr_text,
        "description": candidate.description,
        "tags": candidate.tags,
    }).as_dict()
    caption = build_caption(candidate, platform, settings.site_base)
    return SocialPost(
        id=f"sp_{uuid.uuid4().hex[:12]}",
        platform=platform,
        meme_id=candidate.id,
        meme_phash=candidate.phash or "",
        run_date=run_date,
        status="pending_review",
        caption=caption,
        image_url=(candidate.cached_url or "").strip(),
        target_url=f"{settings.site_base.rstrip('/')}/meme/{candidate.id}",
        idempotency_key=f"{platform}:{candidate.id}",
        score=result.score,
        labels=labels,
        missing_fields=result.missing_fields,
        reason=result.reason,
        scheduled_for=scheduled,
        max_attempts=settings.max_attempts,
        meta={
            "source_platform": candidate.platform,
            "source_url": candidate.source_url,
            "title": candidate.title,
            "breakdown": result.breakdown,
        },
    )


async def run_due(store, settings: Settings, source, *, now: datetime | None = None,
                  dry_run: bool = True, force: bool = False,
                  auto_approve: bool = False, platforms: tuple[str, ...] | None = None,
                  publisher: Publisher | None = None, skip_select: bool = False,
                  verify_media: bool = False, media_transport=None) -> dict:
    """One scheduler tick.

    Default behavior is safe: select candidates into `pending_review` (never
    auto-posts), then preview approved due rows in dry-run mode. Publication
    requires approved rows; `auto_approve=True` is an explicit opt-in for an
    unattended schedule.

    Cross-day backlog: a platform with an unfinished post from an earlier local
    date gets no new selection until that post is resolved (approved and
    published, rejected, or failed). This keeps at most one post per platform
    per day even when a worker was offline for days.
    """
    platforms = tuple(platforms or settings.platforms)
    due_now, current, target = is_due(settings, now)
    run_date = current.date()
    report: dict = {
        "run_date": run_date.isoformat(),
        "now": current.isoformat(),
        "scheduled_for": target.isoformat(),
        "due": due_now,
        "forced": bool(force and not due_now),
        "dry_run": bool(dry_run),
        "platforms": list(platforms),
        "selection": [],
        "selected": [],
        "publish": {},
        "notes": [],
    }
    if not due_now and not force:
        report["notes"].append(
            f"not due yet: {current.isoformat()} < {target.isoformat()} (use --force for a manual tick)"
        )
        return report

    selection_results = []
    if skip_select:
        report["notes"].append("selection skipped by request")
    else:
        active_skipped = [p for p in platforms if store.active_slot(p, run_date) is not None]
        backlog_skipped = [
            p for p in platforms
            if p not in active_skipped and store.has_backlog(p, run_date)
        ]
        needs_selection = [
            p for p in platforms
            if p not in active_skipped and p not in backlog_skipped
        ]
        if active_skipped and not needs_selection and not backlog_skipped:
            report["notes"].append(
                "every requested platform already has a slot for run_date; selection skipped"
            )
        for p in active_skipped:
            report["notes"].append(f"{p}: daily slot already used for {run_date}; selection skipped")
        for p in backlog_skipped:
            report["notes"].append(
                f"{p}: cross-day backlog exists (older unfinished post); selection skipped"
            )
        if not needs_selection:
            if not active_skipped and not backlog_skipped:
                report["notes"].append("no platforms need selection")
        else:
            try:
                fetched = await source.fetch_candidates(settings.recent_days)
            except Exception as e:  # noqa: BLE001 - report source failures honestly
                report["notes"].append(f"candidate fetch failed: {type(e).__name__}: {e}")
                fetched = None
            if fetched is not None:
                report["candidate_window"] = {
                    "window": fetched.window,
                    "recent_days": fetched.recent_days,
                    "rows_returned": fetched.rows_returned,
                    "rows_scanned_all_image_cached": fetched.rows_scanned_all_image_cached,
                    "notes": fetched.notes,
                }
                validator = None
                if verify_media:
                    from .platforms import build_client
                    from .platforms.base import verify_media_url

                    clients = {}
                    for platform in needs_selection:
                        clients[platform] = (
                            publisher._client(platform) if publisher is not None else
                            build_client(platform, env=None, transport=media_transport,
                                         settings=settings)
                        )
                    if media_transport is not None:
                        for platform in needs_selection:
                            clients[platform] = build_client(
                                platform, env={}, transport=media_transport, settings=settings,
                            )

                    def validator(platform, candidate):
                        client = clients.get(platform)
                        if client is None:
                            return verify_media_url(
                                platform, (candidate.cached_url or "").strip(),
                                settings, media_transport,
                            )
                        try:
                            info = client.preflight_media(PlatformRequestFor(candidate, platform))
                            return {"ok": True, **info}
                        except PlatformError as exc:
                            return {"ok": False, "error": str(exc), "code": exc.code}
                selection_results = select_for_day(
                    fetched.candidates, tuple(needs_selection), now=current, store=store,
                    settings=settings, media_validator=validator,
                )
                for res in selection_results:
                    item = res.to_dict()
                    post_brief_item = None
                    if res.chosen is not None:
                        post = _make_post(res.chosen, res, res.platform, run_date, settings, target)
                        created = store.add_post(post)
                        item["queued_post_id"] = post.id if created else None
                        item["inserted"] = created
                        if created:
                            if auto_approve:
                                approve_post(store, post.id, now=current)
                                item["status"] = "approved"
                            else:
                                item["status"] = "pending_review"
                            post_brief_item = {
                                "id": post.id, "platform": post.platform, "meme_id": post.meme_id,
                                "source_platform": res.chosen.platform,
                                "score": round(res.score, 4), "status": item["status"],
                                "title": res.chosen.title,
                                "image_url": post.image_url,
                                "target_url": post.target_url,
                                "labels": res.labels,
                                "missing_fields": res.missing_fields,
                                "reason": res.reason,
                            }
                        else:
                            item["status"] = "not_inserted_duplicate"
                        if post_brief_item is not None:
                            report["selected"].append(post_brief_item)
                    report["selection"].append(item)

    pub = publisher or Publisher(store, settings)
    report["publish"] = pub.publish_due(
        platforms, current, dry_run=dry_run, verify_media=verify_media,
    )
    for platform in platforms:
        summary = report["publish"].get(platform, {})
        store.record_run(
            run_date, platform, current, current + timedelta(seconds=1), dry_run,
            {
                "selection": [s for s in report["selection"] if s["platform"] == platform],
                "publish": summary,
                "forced": report["forced"],
            },
        )
    return report


def summarize_run(report: dict) -> dict:
    """Flatten a run report into counts suitable for logs/notifications."""
    by_platform: dict[str, dict] = {}
    for platform, pub in report.get("publish", {}).items():
        breakdown = {
            k: v for k, v in pub.items() if k != "items"
        }
        breakdown["items"] = [
            {
                "post_id": i.get("post_id"), "meme_id": i.get("meme_id"),
                "status": i.get("status"), "attempt": i.get("attempt"),
                "error": i.get("error"), "missing_credentials": i.get("missing_credentials"),
            }
            for i in pub.get("items", [])
        ]
        by_platform[platform] = breakdown
    return {
        "run_date": report.get("run_date"),
        "due": report.get("due"),
        "dry_run": report.get("dry_run"),
        "selected": len(report.get("selected", [])),
        "publish": by_platform,
        "notes": report.get("notes", []),
    }
