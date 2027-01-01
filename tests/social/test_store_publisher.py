import json
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from social.authcheck import check_accounts_readonly
from social.config import Settings
from social.models import (
    PlatformError,
    PlatformRequest,
    SocialPost,
)
from social.platforms import build_client
from social.platforms.base import (
    HttpTransportError,
    NetworkTransportError,
    image_dimensions,
    make_test_media,
    sniff_image_type,
)
from social.publisher import Publisher, approve_post, reject_post
from social.store import QueueStore

TPE = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 26, 20, 0, tzinfo=TPE)
FULL_ENV = {
    "THREADS_USER_ID": "uid-1", "THREADS_ACCESS_TOKEN": "token-threads-secret",
    "IG_USER_ID": "ig-1", "IG_ACCESS_TOKEN": "token-ig-secret",
    "FB_PAGE_ID": "page-1", "FB_PAGE_ACCESS_TOKEN": "token-fb-secret",
}


class FakeTransport:
    """Scriptable transport: records calls; scripts media GET, status GET, POST."""

    def __init__(self, *, bytes_result=None, status_script=None, post_script=None):
        self.calls = []
        self.get_bytes_calls = []
        self.get_json_calls = []
        self.status_script = list(status_script or [])
        self.post_script = list(post_script or [])
        self.bytes_result = bytes_result
        self.post_calls = 0

    def _media(self, url):
        fmt = "png" if url.lower().split("?")[0].endswith(".png") else "jpeg"
        body = make_test_media(800, 600, fmt)
        return {
            "status": 200,
            "content_type": "image/png" if fmt == "png" else "image/jpeg",
            "content_length": str(len(body)),
            "bytes": body,
            "truncated": False,
        }

    def get_bytes(self, url, timeout, max_bytes=16 * 1024 * 1024):
        self.get_bytes_calls.append({"url": url, "timeout": timeout, "max_bytes": max_bytes})
        if isinstance(self.bytes_result, Exception):
            raise self.bytes_result
        if self.bytes_result is not None:
            return self.bytes_result
        return self._media(url)

    def get_json(self, url, timeout):
        self.get_json_calls.append({"url": url, "timeout": timeout})
        step = self.status_script.pop(0) if self.status_script else None
        if isinstance(step, Exception):
            raise step
        if step is not None:
            return step
        decoded = urllib.parse.unquote(url)
        if "status_code" in decoded:
            return {"status_code": "FINISHED", "status": "Finished"}
        if "/thc-" in decoded or "error_message" in decoded:
            return {"status": "FINISHED"}
        if "fields=access_token" in decoded:
            # Page access-token resolution: returns a distinct Page token that
            # POST /{page}/photos must use (not the System User token).
            return {"access_token": "page-token-1"}
        return {}

    def head(self, url, timeout):
        return {"status": 200, "content_type": "image/jpeg", "content_length": "1234"}

    def post_form(self, url, data, timeout):
        self.calls.append({"url": url, "data": dict(data), "timeout": timeout})
        self.post_calls += 1
        step = self.post_script.pop(0) if self.post_script else {"id": "ok"}
        if isinstance(step, Exception):
            raise step
        return step


def make_post(post_id="p1", platform="threads", meme_id="m1", status="approved", **overrides):
    data = dict(
        id=post_id,
        platform=platform,
        meme_id=meme_id,
        meme_phash=f"ph_{meme_id}",
        run_date=NOW.date(),
        status=status,
        caption="今日迷因\n\n看更多迷因 👉 https://tw-meme.com/meme/m1",
        image_url="https://pub.test/m1.jpg",
        target_url="https://tw-meme.com/meme/m1",
        idempotency_key=f"{platform}:{meme_id}",
        score=0.9,
        labels={"labels": {}, "risk_hits": [], "meme_signal": True},
        missing_fields=["width_height"],
        reason="test",
        scheduled_for=NOW,
        max_attempts=3,
        remote_container_id=overrides.pop("remote_container_id", None),
        meta={"title": "測試"},
    )
    data.update(overrides)
    return SocialPost(**data)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = QueueStore(":memory:")

    def tearDown(self):
        self.store.close()

    def test_unique_constraints_and_slot(self):
        self.assertTrue(self.store.add_post(make_post("p1", status="pending_review")))
        self.assertFalse(self.store.add_post(make_post("p2", meme_id="m1", status="pending_review")))
        self.assertFalse(self.store.add_post(make_post("p3", meme_id="m2", status="pending_review")))
        self.store.update_post("p1", status="rejected")
        # Rejected frees the day slot and the meme/platform pair still guarded.
        self.assertTrue(self.store.add_post(make_post("p4", meme_id="m2", status="pending_review")))
        self.assertIsNotNone(self.store.active_slot("threads", NOW.date()))

    def test_review_transitions(self):
        self.store.add_post(make_post("p1", status="pending_review"))
        approve_post(self.store, "p1", now=NOW)
        self.assertEqual(self.store.get_post("p1").status, "approved")
        reject_post(self.store, "p1", reason="not funny", now=NOW)
        self.assertEqual(self.store.get_post("p1").status, "rejected")
        with self.assertRaises(ValueError):
            approve_post(self.store, "p1", now=NOW)
        with self.assertRaises(ValueError):
            approve_post(self.store, "missing", now=NOW)

    def test_retry_wait_due_comparison_with_mixed_offsets(self):
        self.store.add_post(make_post("p1", status="retry_wait",
                                      next_attempt_at=NOW + timedelta(seconds=60)))
        self.assertEqual(self.store.due_for_publish(NOW), [])
        self.assertEqual(len(self.store.due_for_publish(NOW + timedelta(seconds=60))), 1)

    def test_recover_stale_publishing(self):
        self.store.add_post(make_post(
            "stale", status="publishing",
            updated_at=NOW - timedelta(hours=2),
        ))
        self.store.add_post(make_post(
            "fresh", platform="facebook", meme_id="m2", status="publishing",
            updated_at=NOW - timedelta(seconds=30),
        ))
        recovered = self.store.recover_stale_publishing(NOW, 900)
        self.assertEqual(recovered, ["stale"])
        self.assertEqual(self.store.get_post("stale").status, "verify_required")
        self.assertIn("stale_publishing_recovered", self.store.get_post("stale").last_error)
        self.assertEqual(self.store.get_post("fresh").status, "publishing")

    def test_recover_stale_publishing_ignores_other_statuses(self):
        self.store.add_post(make_post("approved1", status="approved",
                                      updated_at=NOW - timedelta(hours=5)))
        self.assertEqual(self.store.recover_stale_publishing(NOW, 1), [])
        self.assertEqual(self.store.get_post("approved1").status, "approved")

    def test_posted_count_on_local_date(self):
        # 2026-12-26 23:30 UTC == 2026-12-27 07:30 Taipei.
        posted_at = datetime(2026, 12, 26, 23, 30, tzinfo=timezone.utc)
        self.store.add_post(make_post("p1", status="posted", posted_at=posted_at))
        self.assertEqual(self.store.posted_count_on("threads", NOW.date(), TPE), 0)
        self.assertEqual(
            self.store.posted_count_on("threads", datetime(2026, 12, 27).date(), TPE), 1,
        )
        self.assertEqual(self.store.posted_count_on("facebook", NOW.date(), TPE), 0)

    def test_has_backlog(self):
        self.store.add_post(make_post(
            "old_pending", status="pending_review",
            run_date=NOW.date() - timedelta(days=1),
        ))
        self.assertTrue(self.store.has_backlog("threads", NOW.date()))
        self.assertFalse(self.store.has_backlog("facebook", NOW.date()))
        self.assertFalse(self.store.has_backlog("threads", NOW.date() - timedelta(days=1)))
        self.store.update_post("old_pending", status="rejected")
        self.assertFalse(self.store.has_backlog("threads", NOW.date()))

    def test_concurrent_claim_single_winner(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = str(Path(tmp) / "race.db")
            main = QueueStore(db)
            main.add_post(make_post("race", status="approved"))
            barrier = threading.Barrier(2)
            outcomes = []
            lock = threading.Lock()

            def worker():
                conn = QueueStore(db)
                try:
                    barrier.wait(timeout=5)
                    ok = conn.claim_for_publish("race", NOW)
                    with lock:
                        outcomes.append(ok)
                finally:
                    conn.close()

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            self.assertEqual(sorted(outcomes), [False, True])
            self.assertEqual(main.get_post("race").status, "publishing")
            main.close()


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.store = QueueStore(":memory:")
        self.settings = Settings(container_poll_initial_wait_seconds=0, container_poll_interval_seconds=0)

    def tearDown(self):
        self.store.close()

    def _publisher(self, env=None, transport=None, settings=None):
        return Publisher(
            self.store, settings or self.settings,
            env=env if env is not None else {},
            transport=transport or FakeTransport(),
        )

    def test_missing_credentials_do_not_claim_or_burn_attempts(self):
        self.store.add_post(make_post("p1", status="approved", attempts=0))
        transport = FakeTransport()
        report = self._publisher(env={}, transport=transport).publish_due(("threads",), NOW, dry_run=False)
        r = report["threads"]
        self.assertEqual(r["blocked_missing_credentials"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "approved")
        self.assertEqual(post.attempts, 0)
        self.assertEqual(transport.calls, [])
        self.assertEqual(transport.get_bytes_calls, [])
        self.assertEqual(transport.get_json_calls, [])
        self.assertIn("THREADS_USER_ID", r["items"][0]["missing_credentials"])

    def test_dry_run_previews_payload_without_network_or_state_change(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport()
        report = self._publisher(env={}, transport=transport).publish_due(("threads",), NOW, dry_run=True)
        r = report["threads"]
        self.assertEqual(r["dry_run_preview"], 1)
        payload = r["items"][0]["payload"]
        self.assertEqual(payload["calls"][0]["form"]["media_type"], "IMAGE")
        self.assertIn("redacted", payload["calls"][0]["form"]["access_token"])
        self.assertEqual(payload["status_checks"][0]["query"]["fields"], "status,error_message")
        self.assertEqual(transport.calls, [])
        self.assertEqual(transport.get_bytes_calls, [])
        self.assertEqual(transport.get_json_calls, [])
        self.assertEqual(self.store.get_post("p1").status, "approved")

    def test_dry_run_verify_media_ok(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport()
        report = self._publisher(env={}, transport=transport).publish_due(
            ("threads",), NOW, dry_run=True, verify_media=True,
        )
        r = report["threads"]
        item = r["items"][0]
        self.assertEqual(r["dry_run_preview"], 1)
        self.assertEqual(r["verify_failed"], 0)
        self.assertTrue(item["media_verification"]["ok"])
        self.assertEqual(item["media_verification"]["format"], "jpeg")
        self.assertEqual(len(transport.get_bytes_calls), 1)
        self.assertEqual(transport.calls, [])

    def test_dry_run_verify_media_failure_marks_verify_failed(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport(bytes_result={
            "status": 200, "content_type": "text/html", "content_length": "100",
            "bytes": b"<html>not an image</html>", "truncated": False,
        })
        report = self._publisher(env={}, transport=transport).publish_due(
            ("threads",), NOW, dry_run=True, verify_media=True,
        )
        r = report["threads"]
        self.assertEqual(r["dry_run_preview"], 0)
        self.assertEqual(r["verify_failed"], 1)
        item = r["items"][0]
        self.assertEqual(item["status"], "media_verification_failed")
        self.assertFalse(item["media_verification"]["ok"])
        self.assertEqual(self.store.get_post("p1").status, "approved")

    def test_retry_503_then_success(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport(post_script=[
            HttpTransportError(503, "service unavailable"),
            {"id": "container-1"},
            {"id": "remote-post-1"},
        ])
        pub = self._publisher(env=FULL_ENV, transport=transport)
        r1 = pub.publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r1["retry_scheduled"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "retry_wait")
        self.assertEqual(post.attempts, 1)
        self.assertEqual(post.next_attempt_at, NOW + timedelta(seconds=60))
        self.assertEqual(len(self.store.attempts_for("p1")), 1)
        # 503 happened during container creation, so no container exists yet.
        self.assertIsNone(post.remote_container_id)
        # Not due yet.
        r_early = pub.publish_due(("threads",), NOW + timedelta(seconds=30), dry_run=False)["threads"]
        self.assertEqual(r_early["due"], 0)
        self.assertEqual(transport.post_calls, 1)
        # Due and succeeds.
        later = NOW + timedelta(seconds=60)
        r2 = pub.publish_due(("threads",), later, dry_run=False)["threads"]
        self.assertEqual(r2["posted"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "posted")
        self.assertEqual(post.attempts, 2)
        self.assertEqual(post.remote_post_id, "remote-post-1")
        self.assertEqual(post.remote_container_id, "container-1")
        self.assertEqual(post.posted_at, later)
        self.assertEqual(len(transport.get_json_calls), 1)
        attempts = self.store.attempts_for("p1")
        self.assertEqual([a["status"] for a in attempts], ["retry_wait", "posted"])
        self.assertEqual(attempts[0]["http_status"], 503)

    def test_max_attempts_marks_failed(self):
        self.store.add_post(make_post("p1", status="approved", attempts=2, max_attempts=3))
        transport = FakeTransport(post_script=[HttpTransportError(503, "down")])
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["failed"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "failed")
        self.assertEqual(post.attempts, 3)
        self.assertIsNone(post.next_attempt_at)

    def test_permanent_400_does_not_retry(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport(post_script=[HttpTransportError(400, "bad request")])
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["failed"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "failed")
        self.assertEqual(post.attempts, 1)
        # Re-running due does not retry failed rows.
        r2 = self._publisher(env=FULL_ENV, transport=transport).publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r2["due"], 0)

    def test_ambiguous_timeout_requires_verification_no_auto_retry(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport(post_script=[
            {"id": "container-1"},
            NetworkTransportError("timed out", timeout=True),
        ])
        pub = self._publisher(env=FULL_ENV, transport=transport)
        r = pub.publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["verify_required"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "verify_required")
        self.assertEqual(post.attempts, 1)
        self.assertEqual(post.remote_container_id, "container-1")
        # No automatic re-publish on later runs.
        r2 = pub.publish_due(("threads",), NOW + timedelta(hours=2), dry_run=False)["threads"]
        self.assertEqual(r2["due"], 0)
        self.assertEqual(transport.post_calls, 2)

    def test_two_step_retry_reuses_existing_container(self):
        self.store.add_post(make_post("p1", status="approved", remote_container_id="container-existing"))
        transport = FakeTransport(post_script=[{"id": "remote-post-2"}])
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["posted"], 1)
        # Only threads_publish called; threads container creation skipped.
        self.assertEqual(len(transport.calls), 1)
        self.assertTrue(transport.calls[0]["url"].endswith("/threads_publish"))
        self.assertEqual(transport.calls[0]["data"]["creation_id"], "container-existing")
        self.assertEqual(self.store.get_post("p1").remote_post_id, "remote-post-2")
        self.assertEqual(len(transport.get_json_calls), 1)
        self.assertIn("fields=status%2Cerror_message", transport.get_json_calls[0]["url"])

    def test_repeated_run_does_not_repost_posted(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport(post_script=[{"id": "c1"}, {"id": "r1"}])
        pub = self._publisher(env=FULL_ENV, transport=transport)
        self.assertEqual(pub.publish_due(("threads",), NOW, dry_run=False)["threads"]["posted"], 1)
        r2 = pub.publish_due(("threads",), NOW + timedelta(minutes=5), dry_run=False)["threads"]
        self.assertEqual(r2["due"], 0)
        self.assertEqual(transport.post_calls, 2)

    def test_container_in_progress_then_retry_reuses_container(self):
        self.store.add_post(make_post("p1", status="approved"))
        settings = Settings(container_poll_initial_wait_seconds=0, container_poll_interval_seconds=0, container_poll_max_checks=3)
        transport = FakeTransport(
            status_script=[
                {"status": "IN_PROGRESS"}, {"status": "IN_PROGRESS"}, {"status": "IN_PROGRESS"},
                {"status": "FINISHED"},
            ],
            post_script=[{"id": "c-inprog"}, {"id": "remote-1"}],
        )
        pub = self._publisher(env=FULL_ENV, transport=transport, settings=settings)
        r1 = pub.publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r1["retry_scheduled"], 1)
        self.assertEqual(len(transport.get_json_calls), 3)
        self.assertEqual(len(transport.calls), 1)  # only create; no publish yet
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "retry_wait")
        self.assertEqual(post.remote_container_id, "c-inprog")
        self.assertEqual(post.attempts, 1)
        # Retry after delay: reuses container, FINISHED, publishes once.
        r2 = pub.publish_due(("threads",), NOW + timedelta(seconds=61), dry_run=False)["threads"]
        self.assertEqual(r2["posted"], 1)
        self.assertEqual(len(transport.calls), 2)  # create + publish only (one create)
        self.assertEqual(transport.calls[0]["url"].rsplit("/", 1)[-1], "threads")
        self.assertEqual(transport.calls[1]["url"].rsplit("/", 1)[-1], "threads_publish")
        self.assertEqual(transport.calls[1]["data"]["creation_id"], "c-inprog")
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "posted")
        self.assertEqual(post.remote_post_id, "remote-1")
        self.assertEqual(post.attempts, 2)

    def test_container_error_resets_container_and_retries(self):
        self.store.add_post(make_post("p1", status="approved", remote_container_id="bad-container"))
        settings = Settings(container_poll_initial_wait_seconds=0, container_poll_interval_seconds=0, container_poll_max_checks=2)
        transport = FakeTransport(status_script=[
            {"status": "ERROR", "error_message": "bad image"},
            {"status": "FINISHED"},
        ])
        transport.post_script = [{"id": "new-container"}, {"id": "remote-2"}]
        pub = self._publisher(env=FULL_ENV, transport=transport, settings=settings)
        r1 = pub.publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r1["retry_scheduled"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "retry_wait")
        self.assertIsNone(post.remote_container_id)
        self.assertIn("container_error", post.last_error)
        # Next attempt creates a fresh container.
        r2 = pub.publish_due(("threads",), NOW + timedelta(seconds=61), dry_run=False)["threads"]
        self.assertEqual(r2["posted"], 1)
        self.assertEqual(self.store.get_post("p1").remote_container_id, "new-container")
        self.assertEqual(self.store.get_post("p1").remote_post_id, "remote-2")

    def test_container_expired_resets_container(self):
        self.store.add_post(make_post("p1", status="approved", remote_container_id="old-container"))
        settings = Settings(container_poll_initial_wait_seconds=0, container_poll_interval_seconds=0, container_poll_max_checks=1)
        transport = FakeTransport(status_script=[{"status": "EXPIRED"}])
        pub = self._publisher(env=FULL_ENV, transport=transport, settings=settings)
        r = pub.publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["retry_scheduled"], 1)
        post = self.store.get_post("p1")
        self.assertIsNone(post.remote_container_id)
        self.assertIn("container_expired", post.last_error)
        self.assertEqual(transport.post_calls, 0)

    def test_threads_published_container_uses_official_idempotent_publish(self):
        self.store.add_post(make_post("p1", status="approved", remote_container_id="c-pub"))
        settings = Settings(container_poll_initial_wait_seconds=0, container_poll_interval_seconds=0, container_poll_max_checks=1)
        transport = FakeTransport(
            status_script=[{"status": "PUBLISHED"}],
            post_script=[{"id": "existing-post-id"}],
        )
        pub = self._publisher(env=FULL_ENV, transport=transport, settings=settings)
        r = pub.publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["posted"], 1)
        self.assertEqual(self.store.get_post("p1").remote_post_id, "existing-post-id")
        self.assertEqual(len(transport.calls), 1)
        self.assertTrue(transport.calls[0]["url"].endswith("/threads_publish"))
        self.assertEqual(transport.calls[0]["data"]["creation_id"], "c-pub")

    def test_instagram_published_container_never_republished(self):
        self.store.add_post(make_post("p1", platform="instagram", status="approved",
                                      remote_container_id="igc-pub"))
        settings = Settings(container_poll_initial_wait_seconds=0, container_poll_interval_seconds=0, container_poll_max_checks=1)
        transport = FakeTransport(status_script=[{"status_code": "PUBLISHED"}])
        pub = self._publisher(env=FULL_ENV, transport=transport, settings=settings)
        r = pub.publish_due(("instagram",), NOW, dry_run=False)["instagram"]
        self.assertEqual(r["verify_required"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "verify_required")
        self.assertIn("container_already_published", post.last_error)
        self.assertEqual(transport.calls, [])
        # No automatic retry later.
        r2 = pub.publish_due(("instagram",), NOW + timedelta(hours=1), dry_run=False)["instagram"]
        self.assertEqual(r2["due"], 0)
        self.assertEqual(transport.calls, [])

    def test_instagram_container_in_progress_then_finished(self):
        self.store.add_post(make_post("p1", platform="instagram", status="approved"))
        settings = Settings(container_poll_initial_wait_seconds=0, container_poll_interval_seconds=0, container_poll_max_checks=3)
        transport = FakeTransport(
            status_script=[
                {"status_code": "IN_PROGRESS"}, {"status_code": "FINISHED"},
            ],
            post_script=[{"id": "igc-1"}, {"id": "ig-post-1"}],
        )
        pub = self._publisher(env=FULL_ENV, transport=transport, settings=settings)
        r = pub.publish_due(("instagram",), NOW, dry_run=False)["instagram"]
        self.assertEqual(r["posted"], 1)
        self.assertEqual(len(transport.get_json_calls), 2)
        self.assertIn("fields=status_code%2Cstatus", transport.get_json_calls[0]["url"])
        self.assertEqual(self.store.get_post("p1").remote_post_id, "ig-post-1")

    def test_instagram_image_polling_timeout_keeps_container_for_retry(self):
        self.store.add_post(make_post("p1", platform="instagram", status="approved"))
        settings = Settings(container_poll_initial_wait_seconds=0, container_poll_interval_seconds=0, container_poll_max_checks=2)
        transport = FakeTransport(
            status_script=[{"status_code": "IN_PROGRESS"}, {"status_code": "IN_PROGRESS"}],
            post_script=[{"id": "igc-keep"}],
        )
        pub = self._publisher(env=FULL_ENV, transport=transport, settings=settings)
        r = pub.publish_due(("instagram",), NOW, dry_run=False)["instagram"]
        self.assertEqual(r["retry_scheduled"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "retry_wait")
        self.assertEqual(post.remote_container_id, "igc-keep")
        self.assertEqual(transport.post_calls, 1)  # no media_publish

    def test_facebook_5xx_is_ambiguous_and_requires_verification(self):
        self.store.add_post(make_post("p1", platform="facebook", status="approved"))
        transport = FakeTransport(post_script=[HttpTransportError(500, "oops")])
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(
            ("facebook",), NOW, dry_run=False,
        )["facebook"]
        self.assertEqual(r["verify_required"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "verify_required")
        self.assertIn("photo may exist", post.last_error)
        r2 = self._publisher(env=FULL_ENV, transport=transport).publish_due(
            ("facebook",), NOW + timedelta(hours=1), dry_run=False,
        )["facebook"]
        self.assertEqual(r2["due"], 0)

    def test_facebook_network_timeout_is_ambiguous(self):
        self.store.add_post(make_post("p1", platform="facebook", status="approved"))
        transport = FakeTransport(post_script=[NetworkTransportError("reset", timeout=True)])
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(
            ("facebook",), NOW, dry_run=False,
        )["facebook"]
        self.assertEqual(r["verify_required"], 1)
        self.assertIn("network_error", self.store.get_post("p1").last_error)

    def test_daily_cap_defers_second_post(self):
        self.store.add_post(make_post(
            "p1", platform="facebook", meme_id="m1", status="approved",
            run_date=NOW.date() - timedelta(days=1),
        ))
        self.store.add_post(make_post(
            "p2", platform="facebook", meme_id="m2", status="approved",
            run_date=NOW.date(),
        ))
        transport = FakeTransport(post_script=[
            {"id": "fb-photo-1", "post_id": "page_1"},
            {"id": "fb-photo-2", "post_id": "page_2"},
        ])
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(
            ("facebook",), NOW, dry_run=False,
        )["facebook"]
        self.assertEqual(r["posted"], 1)
        self.assertEqual(r["deferred_daily_limit"], 1)
        # One photo publish + one first-comment link post.
        self.assertEqual(transport.post_calls, 2)
        statuses = {p.id: p.status for p in self.store.list_posts()}
        self.assertEqual(statuses["p1"], "posted")
        self.assertEqual(statuses["p2"], "approved")

    def test_stale_publishing_recovered_before_publish(self):
        self.store.add_post(make_post(
            "stale", status="publishing",
            updated_at=NOW - timedelta(hours=1),
        ))
        transport = FakeTransport()
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(
            ("threads",), NOW, dry_run=False,
        )["threads"]
        self.assertEqual(r["recovered_stale"], 1)
        self.assertEqual(self.store.get_post("stale").status, "verify_required")
        self.assertEqual(transport.calls, [])

    def test_preflight_bad_content_type_fails_without_posting(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport(bytes_result={
            "status": 200, "content_type": "text/html", "content_length": "1000",
            "bytes": b"<html>not image</html>", "truncated": False,
        })
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["failed"], 1)
        self.assertEqual(len(transport.get_bytes_calls), 1)
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.store.get_post("p1").status, "failed")

    def test_preflight_missing_image_fails_without_posting(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport(bytes_result=HttpTransportError(404, "not found"))
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["failed"], 1)
        self.assertIn("http_404", self.store.get_post("p1").last_error)
        self.assertEqual(transport.calls, [])

    def test_instagram_and_facebook_clients_end_to_end(self):
        self.store.add_post(make_post("p1", platform="instagram", status="approved"))
        self.store.add_post(make_post("p2", platform="facebook", meme_id="m2", status="approved"))
        transport = FakeTransport(post_script=[
            {"id": "ig-container"}, {"id": "ig-post"},
            {"id": "fb-photo-1", "post_id": "page_1"},
        ])
        report = self._publisher(env=FULL_ENV, transport=transport).publish_due(
            ("instagram", "facebook"), NOW, dry_run=False,
        )
        self.assertEqual(report["instagram"]["posted"], 1)
        self.assertEqual(report["facebook"]["posted"], 1)
        self.assertEqual(self.store.get_post("p1").remote_post_id, "ig-post")
        self.assertEqual(self.store.get_post("p2").remote_post_id, "page_1")
        urls = [c["url"] for c in transport.calls]
        self.assertTrue(urls[0].endswith("/v27.0/ig-1/media"))
        self.assertTrue(urls[1].endswith("/v27.0/ig-1/media_publish"))
        self.assertTrue(urls[2].endswith("/v27.0/page-1/photos"))
        self.assertEqual(transport.calls[2]["data"]["caption"], self.store.get_post("p2").caption)
        self.assertEqual(transport.calls[2]["data"]["published"], "true")
        # IG status was polled with the official status_code field.
        self.assertTrue(any("status_code" in unquote(u["url"])
                            for u in transport.get_json_calls))

    def test_facebook_first_comment_posts_to_post_comments_and_records_id(self):
        self.store.add_post(make_post("p1", platform="facebook", status="approved"))
        transport = FakeTransport(post_script=[
            {"id": "fb-photo-1", "post_id": "page_1_999"},
            {"id": "12345_67890"},
        ])
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(
            ("facebook",), NOW, dry_run=False,
        )["facebook"]
        self.assertEqual(r["posted"], 1)
        self.assertEqual(transport.post_calls, 2)
        photo, comment = transport.calls
        self.assertTrue(photo["url"].endswith("/v27.0/page-1/photos"))
        # Comment must target the published post id (not /{page-id}/comments).
        self.assertTrue(comment["url"].endswith("/v27.0/page_1_999/comments"))
        self.assertEqual(comment["data"]["message"], "https://tw-meme.com/meme/m1")
        self.assertEqual(comment["data"]["access_token"], "page-token-1")
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "posted")
        self.assertEqual(post.fb_comment_id, "12345_67890")
        self.assertEqual(r["items"][0]["fb_comment"]["status"], "posted")
        self.assertIsNone(post.fb_comment_error)
        statuses = [a["status"] for a in self.store.attempts_for("p1")]
        self.assertIn("comment_posted", statuses)

    def test_facebook_first_comment_failure_is_recorded_not_silent(self):
        self.store.add_post(make_post("p1", platform="facebook", status="approved"))
        transport = FakeTransport(post_script=[
            {"id": "fb-photo-1", "post_id": "page_1_999"},
            HttpTransportError(403, '{"error":{"message":"(#200) You do not have sufficient permissions","code":200}}'),
        ])
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(
            ("facebook",), NOW, dry_run=False,
        )["facebook"]
        self.assertEqual(r["posted"], 1)
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "posted")
        self.assertIsNone(post.fb_comment_id)
        self.assertIn("fb_comment_permission", post.fb_comment_error)
        self.assertIn("pages_manage_engagement", post.fb_comment_error)
        attempts = self.store.attempts_for("p1")
        failed = [a for a in attempts if a["status"] == "comment_failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["http_status"], 403)
        self.assertEqual(r["items"][0]["fb_comment"]["status"], "failed")

    def test_facebook_first_comment_is_idempotent_across_runs(self):
        self.store.add_post(make_post("p1", platform="facebook", status="approved"))
        transport = FakeTransport(post_script=[
            {"id": "fb-photo-1", "post_id": "page_1_999"},
            {"id": "12345_67890"},
        ])
        pub = self._publisher(env=FULL_ENV, transport=transport)
        pub.publish_due(("facebook",), NOW, dry_run=False)
        self.assertEqual(transport.post_calls, 2)
        # Next tick: post is no longer due and comment id is stored -> no POST.
        pub.publish_due(("facebook",), NOW + timedelta(minutes=5), dry_run=False)
        self.assertEqual(transport.post_calls, 2)
        self.assertEqual(self.store.get_post("p1").fb_comment_id, "12345_67890")

    def test_facebook_backfill_retries_missing_comment_once(self):
        # A previously posted FB row with no comment id gets the link comment.
        self.store.add_post(make_post(
            "old", platform="facebook", status="posted", remote_post_id="page_1_old",
            posted_at=NOW - timedelta(days=1), fb_comment_id=None,
        ))
        transport = FakeTransport(post_script=[{"id": "comment_old"}])
        pub = self._publisher(env=FULL_ENV, transport=transport)
        r = pub.publish_due(("facebook",), NOW, dry_run=False)["facebook"]
        self.assertEqual(transport.post_calls, 1)
        self.assertTrue(transport.calls[0]["url"].endswith("/v27.0/page_1_old/comments"))
        self.assertEqual(self.store.get_post("old").fb_comment_id, "comment_old")
        self.assertEqual(r["fb_comment_backfill"][0]["status"], "comment_posted")
        # Second tick must not post again.
        pub.publish_due(("facebook",), NOW + timedelta(minutes=5), dry_run=False)
        self.assertEqual(transport.post_calls, 1)

    def test_facebook_ambiguous_comment_failure_not_auto_retried(self):
        self.store.add_post(make_post(
            "old", platform="facebook", status="posted", remote_post_id="page_1_old",
            posted_at=NOW - timedelta(days=1), fb_comment_id=None,
        ))
        transport = FakeTransport(post_script=[HttpTransportError(500, "oops")])
        pub = self._publisher(env=FULL_ENV, transport=transport)
        pub.publish_due(("facebook",), NOW, dry_run=False)
        post = self.store.get_post("old")
        self.assertIn("ambiguous", post.fb_comment_error)
        # Subsequent tick skips it: a 5xx may have created the comment.
        pub.publish_due(("facebook",), NOW + timedelta(minutes=5), dry_run=False)
        self.assertEqual(transport.post_calls, 1)

    def test_old_sqlite_without_comment_columns_is_migrated(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE social_posts (id TEXT PRIMARY KEY, platform TEXT NOT NULL, "
                "meme_id TEXT NOT NULL, meme_phash TEXT NOT NULL, source_platform TEXT, "
                "run_date TEXT NOT NULL, status TEXT NOT NULL, caption TEXT NOT NULL, "
                "image_url TEXT NOT NULL, target_url TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE, "
                "score REAL NOT NULL DEFAULT 0, labels_json TEXT NOT NULL DEFAULT '{}', "
                "missing_fields_json TEXT NOT NULL DEFAULT '[]', reason TEXT NOT NULL DEFAULT '', "
                "scheduled_for TEXT, attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3, "
                "next_attempt_at TEXT, remote_container_id TEXT, remote_post_id TEXT, last_error TEXT, "
                "meta_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "posted_at TEXT, UNIQUE (platform, meme_id))"
            )
            conn.execute(
                "INSERT INTO social_posts (id, platform, meme_id, meme_phash, run_date, status, "
                "caption, image_url, target_url, idempotency_key, remote_post_id, created_at, "
                "updated_at, posted_at) VALUES ('sp_old', 'facebook', 'm1', 'ph', '2026-12-31', "
                "'posted', 'cap', 'https://pub.test/m1.jpg', 'https://tw-meme.com/meme/m1', "
                "'facebook:m1', 'page_1_old', '2026-12-31T00:00:00+00:00', "
                "'2026-12-31T00:00:00+00:00', '2026-12-31T12:00:00+00:00')"
            )
            conn.commit()
            conn.close()
            store = QueueStore(path)
            try:
                rows = store.fb_posts_missing_comment()
                self.assertEqual([r.id for r in rows], ["sp_old"])
                store.update_post("sp_old", fb_comment_id="c1")
                self.assertEqual(store.get_post("sp_old").fb_comment_id, "c1")
            finally:
                store.close()

    def test_default_container_poll_schedule_uses_official_timing(self):
        self.store.add_post(make_post("p1", status="approved"))
        settings = Settings()  # defaults: 30s initial wait, 60s interval, 5 checks, 300s timeout
        transport = FakeTransport(
            status_script=[{"status": "IN_PROGRESS"}] * 5,
            post_script=[{"id": "c-slow"}],
        )
        waits: list[float] = []
        pub = Publisher(self.store, settings, env=FULL_ENV, transport=transport,
                        sleep=waits.append)
        r = pub.publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["retry_scheduled"], 1)
        self.assertEqual(transport.get_json_calls and len(transport.get_json_calls), 5)
        self.assertEqual(waits, [30.0, 60.0, 60.0, 60.0, 60.0])
        self.assertEqual(transport.post_calls, 1)  # only create; never publish before FINISHED
        post = self.store.get_post("p1")
        self.assertEqual(post.status, "retry_wait")
        self.assertEqual(post.remote_container_id, "c-slow")

    def test_instagram_default_poll_schedule_uses_official_timing(self):
        self.store.add_post(make_post("p1", platform="instagram", status="approved"))
        transport = FakeTransport(
            status_script=[
                {"status_code": "IN_PROGRESS"}, {"status_code": "IN_PROGRESS"},
                {"status_code": "FINISHED"},
            ],
            post_script=[{"id": "igc-slow"}, {"id": "ig-post-1"}],
        )
        waits: list[float] = []
        pub = Publisher(self.store, Settings(), env=FULL_ENV, transport=transport,
                        sleep=waits.append)
        r = pub.publish_due(("instagram",), NOW, dry_run=False)["instagram"]
        self.assertEqual(r["posted"], 1)
        self.assertEqual(waits, [30.0, 60.0, 60.0])
        self.assertEqual(len(transport.get_json_calls), 3)

    def test_poll_timeout_bounds_total_wait(self):
        self.store.add_post(make_post("p1", status="approved"))
        settings = Settings(
            container_poll_initial_wait_seconds=30,
            container_poll_interval_seconds=60,
            container_poll_max_checks=5,
            container_poll_timeout_seconds=120,
        )
        transport = FakeTransport(
            status_script=[{"status": "IN_PROGRESS"}] * 5,
            post_script=[{"id": "c-timeout"}],
        )
        waits: list[float] = []
        pub = Publisher(self.store, settings, env=FULL_ENV, transport=transport,
                        sleep=waits.append)
        r = pub.publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["retry_scheduled"], 1)
        self.assertEqual(waits, [30.0, 60.0])
        self.assertLessEqual(sum(waits), 120.0)
        self.assertEqual(len(transport.get_json_calls), 2)

    def test_png_rejected_for_instagram_before_network(self):
        self.store.add_post(make_post("p1", platform="instagram",
                                      image_url="https://pub.test/m1.png"))
        transport = FakeTransport()
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(("instagram",), NOW, dry_run=False)["instagram"]
        self.assertEqual(r["failed"], 1)
        self.assertEqual(transport.get_bytes_calls, [])
        self.assertEqual(transport.calls, [])

    def test_instagram_png_bytes_under_jpg_url_rejected_in_preflight(self):
        self.store.add_post(make_post("p1", platform="instagram", status="approved"))
        png = make_test_media(800, 600, "png")
        transport = FakeTransport(bytes_result={
            "status": 200, "content_type": "image/png", "content_length": str(len(png)),
            "bytes": png, "truncated": False,
        })
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(
            ("instagram",), NOW, dry_run=False,
        )["instagram"]
        self.assertEqual(r["failed"], 1)
        self.assertIn("media_content_type", self.store.get_post("p1").last_error)
        self.assertEqual(transport.calls, [])


def unquote(text):
    return urllib.parse.unquote(text)


class ClientPayloadTests(unittest.TestCase):
    def test_threads_payload_and_limits(self):
        client = build_client("threads", env={}, transport=FakeTransport(), settings=Settings())
        req = make_request("threads", "https://pub.test/a.jpg")
        payload = client.dry_run_payload(req)
        self.assertTrue(payload["calls"][0]["url"].endswith("/<THREADS_USER_ID>/threads"))
        self.assertTrue(payload["calls"][1]["url"].endswith("/<THREADS_USER_ID>/threads_publish"))
        self.assertEqual(payload["calls"][0]["form"]["media_type"], "IMAGE")
        self.assertEqual(payload["calls"][0]["form"]["text"], req.caption)
        self.assertEqual(payload["status_checks"][0]["query"]["fields"], "status,error_message")
        poll = payload["status_checks"][0]["poll"]
        self.assertEqual(poll["wait_after_create_seconds"], 30.0)
        self.assertEqual(poll["poll_interval_seconds"], 60.0)
        self.assertEqual(poll["max_checks"], 5)
        self.assertEqual(poll["max_wait_seconds"], 300.0)
        self.assertEqual(client.required_permissions, ("threads_basic", "threads_content_publish"))
        with self.assertRaises(PlatformError) as ctx:
            client.dry_run_payload(make_request("threads", "https://pub.test/a.jpg", caption="x" * 501))
        self.assertEqual(ctx.exception.code, "caption_too_long")

    def test_instagram_payload_jpeg_only(self):
        client = build_client("instagram", env={}, transport=FakeTransport(), settings=Settings())
        req = make_request("instagram", "https://pub.test/a.jpg")
        payload = client.dry_run_payload(req)
        self.assertTrue(payload["calls"][0]["url"].endswith("/v27.0/<IG_USER_ID>/media"))
        self.assertTrue(payload["calls"][1]["url"].endswith("/v27.0/<IG_USER_ID>/media_publish"))
        self.assertEqual(payload["calls"][0]["form"]["image_url"], req.image_url)
        self.assertEqual(payload["calls"][0]["form"]["caption"], req.caption)
        self.assertEqual(payload["status_checks"][0]["query"]["fields"], "status_code,status")
        self.assertEqual(payload["status_checks"][0]["poll"]["wait_after_create_seconds"], 30.0)
        self.assertEqual(payload["status_checks"][0]["poll"]["poll_interval_seconds"], 60.0)
        self.assertEqual(payload["status_checks"][0]["poll"]["max_checks"], 5)
        self.assertEqual(client.required_permissions, (
            "instagram_basic", "instagram_content_publish", "pages_read_engagement",
        ))
        with self.assertRaises(PlatformError) as ctx:
            client.dry_run_payload(make_request("instagram", "https://pub.test/a.png"))
        self.assertEqual(ctx.exception.code, "invalid_media_format")

    def test_instagram_login_flow_uses_separate_scope_set(self):
        client = build_client(
            "instagram",
            env={"IG_API_BASE_URL": "https://graph.instagram.com"},
            transport=FakeTransport(), settings=Settings(),
        )
        self.assertEqual(client.required_permissions, (
            "instagram_business_basic", "instagram_business_content_publish",
        ))
        # Explicit Facebook graph base keeps the Facebook Login scope set.
        fb = build_client(
            "instagram",
            env={"IG_API_BASE_URL": "https://graph.facebook.com"},
            transport=FakeTransport(), settings=Settings(),
        )
        self.assertEqual(fb.required_permissions, (
            "instagram_basic", "instagram_content_publish", "pages_read_engagement",
        ))

    def test_facebook_payload(self):
        client = build_client("facebook", env={}, transport=FakeTransport(), settings=Settings())
        req = make_request("facebook", "https://pub.test/a.png")
        payload = client.dry_run_payload(req)
        call = payload["calls"][0]
        self.assertTrue(call["url"].endswith("/v27.0/<FB_PAGE_ID>/photos"))
        self.assertEqual(call["form"]["url"], req.image_url)
        self.assertEqual(call["form"]["caption"], req.caption)
        self.assertEqual(call["form"]["published"], "true")
        self.assertEqual(client.required_permissions, ("pages_manage_posts", "pages_read_engagement", "pages_show_list"))

    def test_facebook_publish_uses_page_token_and_page_photos_endpoint(self):
        # Regression for the live 403 (#200) publish_actions error: the
        # System User token must be exchanged for the Page access token, and
        # publish must POST /{FB_PAGE_ID}/photos with that Page token, never the
        # deprecated user-level publish_actions or /me edge.
        transport = FakeTransport(post_script=[{"id": "photo-1", "post_id": "page_1"}])
        client = build_client("facebook", env=FULL_ENV, transport=transport, settings=Settings())
        req = make_request("facebook", "https://pub.test/a.png")
        result = client.publish(req)
        self.assertEqual(result.remote_id, "page_1")
        # First a read-only GET resolves the Page token from the Page edge.
        self.assertEqual(len(transport.get_json_calls), 1)
        self.assertIn("fields=access_token", urllib.parse.unquote(transport.get_json_calls[0]["url"]))
        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertTrue(call["url"].endswith("/v27.0/page-1/photos"))
        self.assertNotIn("/me", call["url"])
        self.assertNotIn("publish_actions", call["url"])
        # The POST uses the resolved Page token, not the System User token.
        self.assertEqual(call["data"]["access_token"], "page-token-1")
        self.assertNotEqual(call["data"]["access_token"], FULL_ENV["FB_PAGE_ACCESS_TOKEN"])
        self.assertEqual(call["data"]["published"], "true")

    def test_facebook_publish_missing_page_token_is_not_ambiguous(self):
        transport = FakeTransport(post_script=[{"id": "x"}])
        transport.get_json = lambda url, timeout: {}  # no access_token returned
        client = build_client("facebook", env=FULL_ENV, transport=transport, settings=Settings())
        with self.assertRaises(PlatformError) as ctx:
            client.publish(make_request("facebook", "https://pub.test/a.png"))
        self.assertEqual(ctx.exception.code, "page_token_missing")
        self.assertFalse(ctx.exception.ambiguous)
        self.assertEqual(transport.calls, [])  # never POSTed without a Page token


class PreflightTests(unittest.TestCase):
    def _client(self, platform, transport=None):
        return build_client(platform, env={}, transport=transport or FakeTransport(),
                            settings=Settings())

    def _media_result(self, body, content_type):
        return {
            "status": 200, "content_type": content_type,
            "content_length": str(len(body)), "bytes": body, "truncated": False,
        }

    def test_image_byte_parsers(self):
        jpeg = make_test_media(640, 480, "jpeg")
        png = make_test_media(320, 400, "png")
        self.assertEqual(image_dimensions(jpeg), (640, 480, "jpeg"))
        self.assertEqual(image_dimensions(png), (320, 400, "png"))
        self.assertEqual(sniff_image_type(jpeg), "image/jpeg")
        self.assertEqual(sniff_image_type(png), "image/png")
        self.assertIsNone(image_dimensions(b"not image"))
        self.assertEqual(sniff_image_type(b"not image"), "")

    def test_threads_accepts_jpeg_and_png(self):
        for ext, fmt in ((".jpg", "jpeg"), (".png", "png")):
            t = FakeTransport()
            info = self._client("threads", t).preflight_media(
                make_request("threads", f"https://pub.test/a{ext}"),
            )
            self.assertEqual(info["format"], fmt)
            self.assertEqual(info["width"], 800)

    def test_preflight_rejects_tiny_width(self):
        body = make_test_media(200, 200, "jpeg")
        t = FakeTransport(bytes_result=self._media_result(body, "image/jpeg"))
        with self.assertRaises(PlatformError) as ctx:
            self._client("threads", t).preflight_media(make_request("threads", "https://pub.test/a.jpg"))
        self.assertEqual(ctx.exception.code, "media_width_too_small")

    def test_preflight_rejects_bad_aspect_ratio_for_instagram(self):
        body = make_test_media(400, 1000, "jpeg")
        t = FakeTransport(bytes_result=self._media_result(body, "image/jpeg"))
        with self.assertRaises(PlatformError) as ctx:
            self._client("instagram", t).preflight_media(
                make_request("instagram", "https://pub.test/a.jpg"),
            )
        self.assertEqual(ctx.exception.code, "media_aspect_ratio")

    def test_media_size_limits_match_official_limits(self):
        fb = self._client("facebook")
        self.assertEqual(fb.media_max_bytes, 10 * 1024 * 1024)
        fb.validate_media_profile(content_type="image/jpeg", width=800, height=600,
                                  length=10 * 1024 * 1024)
        with self.assertRaises(PlatformError) as ctx:
            fb.validate_media_profile(content_type="image/jpeg", width=800, height=600,
                                      length=10 * 1024 * 1024 + 1)
        self.assertEqual(ctx.exception.code, "media_too_large")
        ig = self._client("instagram")
        self.assertEqual(ig.media_max_bytes, 8 * 1024 * 1024)
        ig.validate_media_profile(content_type="image/jpeg", width=800, height=600,
                                  length=8 * 1024 * 1024)
        with self.assertRaises(PlatformError) as ctx:
            ig.validate_media_profile(content_type="image/jpeg", width=800, height=600,
                                      length=8 * 1024 * 1024 + 1)
        self.assertEqual(ctx.exception.code, "media_too_large")

    def test_instagram_aspect_ratio_boundaries_from_actual_bytes(self):
        ig = self._client("instagram")
        for width, height in ((800, 1000), (1910, 1000)):  # 0.8 and 1.91 inclusive
            body = make_test_media(width, height, "jpeg")
            t = FakeTransport(bytes_result=self._media_result(body, "image/jpeg"))
            info = self._client("instagram", t).preflight_media(
                make_request("instagram", "https://pub.test/a.jpg"),
            )
            self.assertEqual((info["width"], info["height"]), (width, height))
        for width, height in ((799, 1000), (1911, 1000)):
            body = make_test_media(width, height, "jpeg")
            t = FakeTransport(bytes_result=self._media_result(body, "image/jpeg"))
            with self.assertRaises(PlatformError) as ctx:
                self._client("instagram", t).preflight_media(
                    make_request("instagram", "https://pub.test/a.jpg"),
                )
            self.assertEqual(ctx.exception.code, "media_aspect_ratio")

    def test_preflight_rejects_truncated_or_too_large(self):
        body = make_test_media(800, 600, "jpeg")
        result = self._media_result(body, "image/jpeg")
        result["truncated"] = True
        t = FakeTransport(bytes_result=result)
        with self.assertRaises(PlatformError) as ctx:
            self._client("threads", t).preflight_media(make_request("threads", "https://pub.test/a.jpg"))
        self.assertEqual(ctx.exception.code, "media_too_large")

    def test_verify_media_url_reports_ok_and_failure(self):
        from social.platforms.base import verify_media_url

        ok = verify_media_url("threads", "https://pub.test/a.jpg", Settings(), FakeTransport())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["format"], "jpeg")
        bad = verify_media_url(
            "threads", "https://pub.test/a.jpg", Settings(),
            FakeTransport(bytes_result={"status": 404, "content_type": "text/html",
                                        "content_length": "0", "bytes": b"", "truncated": False}),
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "media_unavailable")


class AuthCheckTests(unittest.TestCase):
    def test_missing_credentials_skipped_without_network(self):
        transport = FakeTransport()
        report = check_accounts_readonly(env={}, transport=transport, settings=Settings())
        self.assertEqual(report["checked_count"], 0)
        self.assertEqual(transport.get_json_calls, [])
        for platform in ("threads", "instagram", "facebook"):
            entry = report["platforms"][platform]
            self.assertEqual(entry["status"], "skipped_missing_credentials")
            self.assertTrue(entry["required_permissions"])
        ig = report["platforms"]["instagram"]
        self.assertEqual(ig["login_flow"], "facebook_login")
        self.assertEqual(ig["required_permissions"], [
            "instagram_basic", "instagram_content_publish", "pages_read_engagement",
        ])
        self.assertEqual(len(ig["account_prerequisites"]), 2)
        self.assertIn("MANAGE or CREATE_CONTENT", ig["account_prerequisites"][1])

    def test_check_accounts_instagram_login_flow_scopes(self):
        transport = FakeTransport()
        report = check_accounts_readonly(
            env={"IG_API_BASE_URL": "https://graph.instagram.com"},
            transport=transport, settings=Settings(),
        )
        ig = report["platforms"]["instagram"]
        self.assertEqual(ig["login_flow"], "instagram_login")
        self.assertEqual(ig["required_permissions"], [
            "instagram_business_basic", "instagram_business_content_publish",
        ])
        self.assertIn("instagram_business_*", ig["live_scope_verification"])
        self.assertEqual(transport.get_json_calls, [])

    def test_identity_checks_use_get_only_and_never_return_tokens(self):
        class AuthTransport:
            def __init__(self):
                self.urls = []

            def get_json(self, url, timeout):
                self.urls.append(url)
                json_url = urllib.parse.unquote(url)
                if "/content_publishing_limit" in json_url:
                    return {"quota_usage": 2, "config": {"quota_total": 100}}
                if "graph.threads.com" in json_url:
                    return {"id": "uid-1", "username": "threads_user"}
                if "/ig-1" in json_url:
                    return {"id": "ig-1", "username": "ig_user"}
                return {"id": "page-1", "name": "Page", "category": "Community"}

            def post_form(self, *args, **kwargs):
                raise AssertionError("read-only check must not POST")

        t = AuthTransport()
        report = check_accounts_readonly(env=FULL_ENV, transport=t, settings=Settings())
        self.assertEqual(report["checked_count"], 3)
        self.assertEqual(report["platforms"]["threads"]["identity"]["username"], "threads_user")
        self.assertEqual(report["platforms"]["instagram"]["identity"]["username"], "ig_user")
        self.assertEqual(report["platforms"]["instagram"]["publishing_limit"]["quota_usage"], 2)
        self.assertEqual(report["platforms"]["facebook"]["identity"]["id"], "page-1")
        dumped = json.dumps(report, ensure_ascii=False)
        for name in ("THREADS_ACCESS_TOKEN", "IG_ACCESS_TOKEN", "FB_PAGE_ACCESS_TOKEN"):
            self.assertNotIn(FULL_ENV[name], dumped)
        # All requests are GET and only identity/quota endpoints.
        self.assertEqual(len(t.urls), 4)
        self.assertTrue(all("access_token" in urllib.parse.unquote(u) for u in t.urls))

    def test_http_error_message_redacts_token(self):
        class FailingTransport:
            def get_json(self, url, timeout):
                token = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["access_token"][0]
                raise HttpTransportError(400, f"invalid token {token} for request")

        report = check_accounts_readonly(env=FULL_ENV, transport=FailingTransport(), settings=Settings())
        dumped = json.dumps(report, ensure_ascii=False)
        for name in ("THREADS_ACCESS_TOKEN", "IG_ACCESS_TOKEN", "FB_PAGE_ACCESS_TOKEN"):
            self.assertNotIn(FULL_ENV[name], dumped)
        entry = report["platforms"]["threads"]
        self.assertEqual(entry["status"], "check_failed")
        self.assertNotIn("token-threads-secret", entry["error"]["message"])


from social.models import PlatformRequest


def make_request(platform, image_url, caption="迷因測試"):
    return PlatformRequest(
        platform=platform, image_url=image_url, caption=caption,
        target_url="https://tw-meme.com/meme/m1", meme_id="m1",
        idempotency_key=f"{platform}:m1", title="測試",
    )


if __name__ == "__main__":
    unittest.main()
