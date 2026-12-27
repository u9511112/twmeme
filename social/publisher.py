"""Review transitions and retry-aware publishing for the social queue."""

from __future__ import annotations

from datetime import datetime, timedelta

from .config import Settings, local_now
from .models import (
    PlatformError,
    PlatformRequest,
    SocialPost,
)
from .platforms import build_client
from .store import QueueStore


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
                 transport=None, clients: dict | None = None):
        self.store = store
        self.settings = settings
        self.env = env
        self.transport = transport
        self.clients = clients

    def _client(self, platform: str):
        if self.clients and platform in self.clients:
            return self.clients[platform]
        return build_client(platform, env=self.env, transport=self.transport, settings=self.settings)

    def publish_due(self, platforms: tuple[str, ...], now: datetime, *,
                    dry_run: bool = True) -> dict:
        now = local_now(self.settings, now)
        report: dict = {}
        for platform in platforms:
            report[platform] = self._publish_platform(platform, now, dry_run=dry_run)
        return report

    def _publish_platform(self, platform: str, now: datetime, *, dry_run: bool) -> dict:
        due_posts = self.store.due_for_publish(now, platform)
        summary = {
            "due": len(due_posts),
            "dry_run_preview": 0,
            "posted": 0,
            "retry_scheduled": 0,
            "failed": 0,
            "verify_required": 0,
            "blocked_missing_credentials": 0,
            "skipped": 0,
            "items": [],
        }
        if not due_posts:
            return summary
        client = self._client(platform)
        creds = client.credential_status()
        for post in due_posts:
            req = _post_request(post, title=str(post.meta.get("title") or ""))
            if dry_run:
                try:
                    payload = client.dry_run_payload(req)
                    status = "dry_run_preview"
                    summary["dry_run_preview"] += 1
                except PlatformError as e:
                    payload = {"error": str(e), "code": e.code}
                    status = "invalid_request"
                    summary["failed"] += 1
                summary["items"].append({
                    "post_id": post.id, "meme_id": post.meme_id, "status": status,
                    "attempts": post.attempts, "next_attempt_at": post.next_attempt_at,
                    "payload": payload, "missing_credentials": creds["missing"],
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
            summary["items"].append(outcome)
        return summary

    def _attempt(self, client, post: SocialPost, now: datetime) -> dict:
        attempt_no = post.attempts + 1
        started = now
        finished = started

        def on_container(container_id: str) -> None:
            self.store.update_post(post.id, remote_container_id=container_id, updated_at=finished)

        req = _post_request(post, title=str(post.meta.get("title") or ""))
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
            return {
                "post_id": post.id, "meme_id": post.meme_id, "status": "posted",
                "attempt": attempt_no, "remote_post_id": result.remote_id,
                "container_id": result.container_id,
            }
        except PlatformError as e:
            finished = now
            error_text = f"{e.code or 'platform_error'}: {e}"[:1000]
            fields = {
                "attempts": attempt_no,
                "last_error": error_text,
                "updated_at": finished,
            }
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
                "ambiguous": e.ambiguous, "next_attempt_at": fields.get("next_attempt_at"),
            }
