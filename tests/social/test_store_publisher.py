import unittest
from datetime import datetime, timedelta, timezone

from social.config import Settings
from social.models import (
    PlatformError,
    SocialPost,
)
from social.platforms import build_client
from social.platforms.base import HttpTransportError, NetworkTransportError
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
    """Scriptable transport: records calls; scripts HEAD and POST results."""

    def __init__(self, *, head_result=None, post_script=None):
        self.calls = []
        self.head_calls = []
        self.head_result = head_result or {
            "status": 200, "content_type": "image/jpeg", "content_length": "12345",
        }
        self.post_script = list(post_script or [])
        self.post_calls = 0

    def head(self, url, timeout):
        self.head_calls.append({"url": url, "timeout": timeout})
        return self.head_result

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


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.store = QueueStore(":memory:")
        self.settings = Settings()

    def tearDown(self):
        self.store.close()

    def _publisher(self, env=None, transport=None):
        return Publisher(self.store, self.settings, env=env if env is not None else {},
                         transport=transport or FakeTransport())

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
        self.assertEqual(transport.head_calls, [])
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
        self.assertEqual(transport.calls, [])
        self.assertEqual(transport.head_calls, [])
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

    def test_repeated_run_does_not_repost_posted(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport(post_script=[{"id": "c1"}, {"id": "r1"}])
        pub = self._publisher(env=FULL_ENV, transport=transport)
        self.assertEqual(pub.publish_due(("threads",), NOW, dry_run=False)["threads"]["posted"], 1)
        r2 = pub.publish_due(("threads",), NOW + timedelta(minutes=5), dry_run=False)["threads"]
        self.assertEqual(r2["due"], 0)
        self.assertEqual(transport.post_calls, 2)

    def test_preflight_bad_content_type_fails_without_posting(self):
        self.store.add_post(make_post("p1", status="approved"))
        transport = FakeTransport(head_result={"status": 200, "content_type": "text/html", "content_length": "1000"})
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(("threads",), NOW, dry_run=False)["threads"]
        self.assertEqual(r["failed"], 1)
        self.assertEqual(len(transport.head_calls), 1)
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.store.get_post("p1").status, "failed")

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

    def test_png_rejected_for_instagram_before_network(self):
        self.store.add_post(make_post("p1", platform="instagram",
                                      image_url="https://pub.test/m1.png"))
        transport = FakeTransport()
        r = self._publisher(env=FULL_ENV, transport=transport).publish_due(("instagram",), NOW, dry_run=False)["instagram"]
        self.assertEqual(r["failed"], 1)
        self.assertEqual(transport.head_calls, [])
        self.assertEqual(transport.calls, [])


class ClientPayloadTests(unittest.TestCase):
    def test_threads_payload_and_limits(self):
        client = build_client("threads", env={}, transport=FakeTransport(), settings=Settings())
        req = make_request("threads", "https://pub.test/a.jpg")
        payload = client.dry_run_payload(req)
        self.assertTrue(payload["calls"][0]["url"].endswith("/<THREADS_USER_ID>/threads"))
        self.assertTrue(payload["calls"][1]["url"].endswith("/<THREADS_USER_ID>/threads_publish"))
        self.assertEqual(payload["calls"][0]["form"]["media_type"], "IMAGE")
        self.assertEqual(payload["calls"][0]["form"]["text"], req.caption)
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
        with self.assertRaises(PlatformError) as ctx:
            client.dry_run_payload(make_request("instagram", "https://pub.test/a.png"))
        self.assertEqual(ctx.exception.code, "invalid_media_format")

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


from social.models import PlatformRequest


def make_request(platform, image_url, caption="迷因測試"):
    return PlatformRequest(
        platform=platform, image_url=image_url, caption=caption,
        target_url="https://tw-meme.com/meme/m1", meme_id="m1",
        idempotency_key=f"{platform}:m1", title="測試",
    )


if __name__ == "__main__":
    unittest.main()
