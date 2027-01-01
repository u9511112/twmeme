"""Review transitions and retry-aware publishing for the social queue."""

from __future__ import annotations

import logging

from collections import Counter
from datetime import datetime, timedelta

from .config import Settings, local_now
from .models import (
    PlatformError,
    PlatformRequest,
    SocialPost,
)
from .platforms import build_client
from .store import QueueStore

logger = logging.getLogger(__name__)


def _post_request(post: SocialPost, *, title: str = "") -> PlatformRequest:
    return PlatformRequest(
        platform=post.platform,
        image_url=post.image_url,
        caption=post.caption,
        target_url=post.target_url,
        meme_id=post.meme_id,
        idempotency_key=post.idempotency_key,
        title=title,
    )


def approve_post(store: QueueStore, post_id: str, now: datetime | None = None) -> SocialPost:
    post = store.get_post(post_id)
    if post is None:
        raise ValueError(f"post not found: {post_id}")
    if post.status == "approved":
        return post
    if post.status != "pending_review":
        raise ValueError(f"cannot approve post in status {post.status}")
    updated = store.update_post(post_id, status="approved", updated_at=now or local_now(Settings()))
    assert updated is not None
    return updated


def reject_post(store: QueueStore, post_id: str, reason: str = "", now: datetime | None = None) -> SocialPost:
    post = store.get_post(post_id)
    if post is None:
        raise ValueError(f"post not found: {post_id}")
    if post.status not in ("pending_review", "approved"):
        raise ValueError(f"cannot reject post in status {post.status}")
    updated = store.update_post(
        post_id, status="rejected", last_error=(reason or None),
        updated_at=now or local_now(Settings()),
    )
    assert updated is not None
    return updated


class Publisher:
    def __init__(self, store: QueueStore, settings: Settings, *, env=None,
                 transport=None, clients: dict | None = None, sleep=None):
        self.store = store
        self.settings = settings
        self.env = env
        self.transport = transport
        self.clients = clients
        self.sleep = sleep

    def _client(self, platform: str):
        if self.clients and platform in self.clients:
            return self.clients[platform]
        return build_client(platform, env=self.env, transport=self.transport,
                            settings=self.settings, sleep=self.sleep)

    def publish_due(self, platforms: tuple[str, ...], now: datetime, *,
                    dry_run: bool = True, verify_media: bool = False) -> dict:
        now = local_now(self.settings, now)
        recovered = self.store.recover_stale_publishing(
            now, self.settings.publishing_stale_seconds,
        )
        recovered_counts: Counter = Counter()
        for post_id in recovered:
            post = self.store.get_post(post_id)
            if post is not None:
                recovered_counts[post.platform] += 1
        report: dict = {}
        for platform in platforms:
            summary = self._publish_platform(
                platform, now, dry_run=dry_run, verify_media=verify_media,
            )
            summary["recovered_stale"] = recovered_counts.get(platform, 0)
            report[platform] = summary
        return report

    def _publish_platform(self, platform: str, now: datetime, *,
                          dry_run: bool, verify_media: bool = False) -> dict:
        due_posts = self.store.due_for_publish(now, platform)
        limit = max(1, int(self.settings.per_platform_per_day))
        posted_today = self.store.posted_count_on(platform, now.date(), now.tzinfo)
        summary = {
            "due": len(due_posts),
            "dry_run_preview": 0,
            "posted": 0,
            "retry_scheduled": 0,
            "failed": 0,
            "verify_required": 0,
            "verify_failed": 0,
            "blocked_missing_credentials": 0,
            "deferred_daily_limit": 0,
            "recovered_stale": 0,
            "skipped": 0,
            "daily_limit": limit,
            "posted_today_before_run": posted_today,
            "items": [],
        }
        client = None
        if due_posts or (platform == "facebook" and not dry_run):
            client = self._client(platform)
        if client is not None:
            # Backfill first: earlier FB posts that went out without the link
            # comment get one now (idempotent; rows with fb_comment_id skipped).
            fill = self._fill_missing_fb_comments(client, platform, now, dry_run=dry_run)
            if fill:
                summary["fb_comment_backfill"] = fill
                summary["items"].extend(fill)
        if not due_posts:
            return summary
        creds = client.credential_status()
        for post in due_posts:
            req = _post_request(post, title=str(post.meta.get("title") or ""))
            if posted_today >= limit:
                summary["deferred_daily_limit"] += 1
                summary["items"].append({
                    "post_id": post.id, "meme_id": post.meme_id,
                    "status": "deferred_daily_limit",
                    "posted_today": posted_today, "daily_limit": limit,
                })
                continue
            if dry_run:
                try:
                    payload = client.dry_run_payload(req)
                    status = "dry_run_preview"
                    summary["dry_run_preview"] += 1
                    verification = None
                    if verify_media:
                        try:
                            info = client.preflight_media(req)
                            verification = {"ok": True, **info}
                        except PlatformError as ve:
                            verification = {
                                "ok": False, "error": str(ve), "code": ve.code,
                                "retryable": ve.retryable,
                            }
                            status = "media_verification_failed"
                            summary["dry_run_preview"] -= 1
                            summary["verify_failed"] += 1
                except PlatformError as e:
                    payload = {"error": str(e), "code": e.code}
                    status = "invalid_request"
                    summary["failed"] += 1
                    verification = None
                summary["items"].append({
                    "post_id": post.id, "meme_id": post.meme_id, "status": status,
                    "attempts": post.attempts, "next_attempt_at": post.next_attempt_at,
                    "payload": payload, "missing_credentials": creds["missing"],
                    "media_verification": verification,
                })
                continue
            if not creds["complete"]:
                # Do not burn attempts or claim the row when credentials are missing.
                summary["blocked_missing_credentials"] += 1
                summary["items"].append({
                    "post_id": post.id, "meme_id": post.meme_id,
                    "status": "blocked_missing_credentials",
                    "missing_credentials": creds["missing"],
                })
                continue
            if not self.store.claim_for_publish(post.id, now):
                summary["skipped"] += 1
                summary["items"].append({
                    "post_id": post.id, "meme_id": post.meme_id,
                    "status": "skipped_not_claimable",
                })
                continue
            outcome = self._attempt(client, post, now)
            summary[outcome["status"]] = summary.get(outcome["status"], 0) + 1
            if outcome["status"] == "posted":
                posted_today += 1
            summary["items"].append(outcome)
        return summary

    def _fb_first_comment(self, client, post: SocialPost, now: datetime, *,
                          attempt_no: int) -> dict:
        """Post the tw-meme.com link as the Page's first comment on a FB post.

        Idempotent: if `fb_comment_id` is already stored the comment exists and
        nothing is sent again. Any failure is stored in `fb_comment_error` and
        in the attempt ledger (never swallowed into a log line only).
        """
        if post.fb_comment_id:
            return {"status": "skipped_exists", "fb_comment_id": post.fb_comment_id}
        site_base = str(self.settings.site_base or "https://tw-meme.com").rstrip("/")
        meme_link = f"{site_base}/meme/{post.meme_id}"
        try:
            comment_id = client.post_comment(str(post.remote_post_id or ""), meme_link)
        except PlatformError as ce:
            error_text = f"{ce.code or 'fb_comment_error'}: {ce}"[:1000]
            if ce.ambiguous:
                error_text += " (ambiguous: comment may exist; verify manually)"
            logger.warning("Facebook first comment failed for %s: %s", post.id, error_text)
            self.store.update_post(post.id, fb_comment_error=error_text, updated_at=now)
            self.store.record_attempt(
                post.id, attempt_no, "comment_failed", http_status=ce.status,
                error=error_text, started_at=now, finished_at=now,
            )
            return {"status": "failed", "error": error_text, "code": ce.code}
        except Exception as ce:  # last resort: still never silent
            error_text = f"fb_comment_error: {type(ce).__name__}: {ce}"[:1000]
            logger.warning("Facebook first comment failed for %s: %s", post.id, error_text)
            self.store.update_post(post.id, fb_comment_error=error_text, updated_at=now)
            self.store.record_attempt(
                post.id, attempt_no, "comment_failed", error=error_text,
                started_at=now, finished_at=now,
            )
            return {"status": "failed", "error": error_text, "code": "fb_comment_error"}
        self.store.update_post(
            post.id, fb_comment_id=str(comment_id), fb_comment_error=None, updated_at=now,
        )
        self.store.record_attempt(
            post.id, attempt_no, "comment_posted", started_at=now, finished_at=now,
        )
        return {"status": "posted", "fb_comment_id": str(comment_id)}

    def _fill_missing_fb_comments(self, client, platform: str, now: datetime, *,
                                  dry_run: bool) -> list[dict]:
        """Retry the first comment for earlier FB posts that posted without one.

        Runs on every publish tick (before new due posts). A post that already
        has `fb_comment_id` is never commented again; an ambiguous failure
        (5xx / network after the POST) stops automatic retries for that row so
        the comment is not duplicated. Only Facebook is affected.
        """
        if platform != "facebook" or dry_run:
            return []
        results: list[dict] = []
        for post in self.store.fb_posts_missing_comment():
            if not post.remote_post_id:
                continue
            # Ambiguous (5xx/network) means the comment may already exist on
            # Facebook; never retry those automatically or we could duplicate it.
            if post.fb_comment_error and "ambiguous" in post.fb_comment_error.lower():
                continue
            res = self._fb_first_comment(client, post, now, attempt_no=post.attempts + 1)
            results.append({"post_id": post.id, "meme_id": post.meme_id,
                            "status": "comment_" + res["status"],
                            "fb_comment_id": res.get("fb_comment_id"),
                            "error": res.get("error")})
        return results

    def _attempt(self, client, post: SocialPost, now: datetime) -> dict:
        attempt_no = post.attempts + 1
        started = now
        finished = started

        def on_container(container_id: str) -> None:
            self.store.update_post(post.id, remote_container_id=container_id, updated_at=finished)

        req = _post_request(post, title=str(post.meta.get("title") or ""))
        try:
            from .watermark import prepare_posting_image
            wm_url, wm_applied = prepare_posting_image(
                req.image_url, post.meme_id, env=self.env,
            )
            if wm_applied:
                req.image_url = wm_url
        except Exception as wm_exc:  # watermark must never block posting
            logger.warning("Watermark prep skipped for %s: %s", post.id, wm_exc)
        try:
            client.preflight_media(req)
            result = client.publish(
                req,
                existing_container_id=post.remote_container_id,
                on_container=on_container,
            )
            finished = now
            self.store.update_post(
                post.id, status="posted", attempts=attempt_no, remote_post_id=result.remote_id,
                remote_container_id=result.container_id or post.remote_container_id,
                last_error=None, next_attempt_at=None, posted_at=finished,
                updated_at=finished,
            )
            self.store.record_attempt(
                post.id, attempt_no, "posted", started_at=started, finished_at=finished,
            )
            comment = None
            # For Facebook: post the site link as the first comment on success.
            # Failures are recorded on the row; they never undo the publish.
            if post.platform == "facebook":
                updated = self.store.get_post(post.id) or post
                comment = self._fb_first_comment(client, updated, now, attempt_no=attempt_no)
            return {
                "post_id": post.id, "meme_id": post.meme_id, "status": "posted",
                "attempt": attempt_no, "remote_post_id": result.remote_id,
                "container_id": result.container_id,
                "fb_comment": comment,
            }
        except PlatformError as e:
            finished = now
            error_text = f"{e.code or 'platform_error'}: {e}"[:1000]
            fields = {
                "attempts": attempt_no,
                "last_error": error_text,
                "updated_at": finished,
            }
            if e.reset_container:
                fields["remote_container_id"] = None
            if e.ambiguous:
                # The remote side may have accepted the post. Do not auto-retry
                # or re-publish: require a human to check the platform first.
                status = "verify_required"
                fields.update(status=status, next_attempt_at=None)
                outcome_status = "verify_required"
            elif e.retryable and attempt_no < post.max_attempts:
                delay = min(
                    self.settings.retry_max_seconds,
                    self.settings.retry_base_seconds * (2 ** (attempt_no - 1)),
                )
                status = "retry_wait"
                fields.update(status=status, next_attempt_at=finished + timedelta(seconds=delay))
                outcome_status = "retry_scheduled"
            else:
                status = "failed"
                fields.update(status=status, next_attempt_at=None)
                outcome_status = "failed"
            self.store.update_post(post.id, **fields)
            self.store.record_attempt(
                post.id, attempt_no, status, http_status=e.status, error=error_text,
                started_at=started, finished_at=finished,
            )
            return {
                "post_id": post.id, "meme_id": post.meme_id, "status": outcome_status,
                "attempt": attempt_no, "error": error_text,
                "http_status": e.status, "retryable": e.retryable,
                "ambiguous": e.ambiguous, "container_status": e.container_status,
                "reset_container": e.reset_container,
                "next_attempt_at": fields.get("next_attempt_at"),
            }
