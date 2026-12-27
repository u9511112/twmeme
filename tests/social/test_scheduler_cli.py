import asyncio
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from social.cli import main
from social.config import Settings
from social.models import Candidate, SocialPost
from social.neon_source import CandidateFetch
from social.scheduler import is_due, run_due
from social.store import QueueStore

TPE = timezone(timedelta(hours=8))


def cand(meme_id="m1", platform="ptt", **overrides):
    data = dict(
        id=meme_id,
        platform=platform,
        source_url="https://example.test/p",
        media_url="https://example.test/raw.jpg",
        cached_url=f"https://pub.test/{meme_id}.jpg",
        media_type="image",
        title=f"上班好累 {meme_id}",
        ocr_text="不想上班",
        description="週一症候群",
        tags=["反應圖", "職場", "搞笑"],
        like_count=10,
        share_count=0,
        comment_count=0,
        trending_score=0,
        fetched_at=datetime(2026, 12, 24, tzinfo=timezone.utc),
        phash=f"ph_{meme_id}",
    )
    data.update(overrides)
    return Candidate(**data)


class FakeSource:
    def __init__(self, candidates=None, exc=None):
        self.candidates = candidates or []
        self.exc = exc
        self.calls = []

    async def fetch_candidates(self, recent_days=30):
        self.calls.append(recent_days)
        if self.exc:
            raise self.exc
        return CandidateFetch(
            candidates=self.candidates, window="recent", recent_days=recent_days,
            rows_returned=len(self.candidates), rows_scanned_all_image_cached=len(self.candidates),
        )


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.store = QueueStore(":memory:")
        self.settings = Settings()

    def tearDown(self):
        self.store.close()

    def test_is_due_at_2000_taipei(self):
        due, now, target = is_due(self.settings, datetime(2026, 12, 26, 19, 59, tzinfo=TPE))
        self.assertFalse(due)
        self.assertEqual(target.hour, 20)
        due2, _, _ = is_due(self.settings, datetime(2026, 12, 26, 20, 0, tzinfo=TPE))
        self.assertTrue(due2)
        # UTC equivalent: 12:00 UTC == 20:00 Taipei.
        due3, now3, _ = is_due(self.settings, datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc))
        self.assertTrue(due3)
        self.assertEqual(now3.hour, 20)

    def test_not_due_does_nothing(self):
        source = FakeSource([cand()])
        report = asyncio.run(run_due(
            self.store, self.settings, source, now=datetime(2026, 12, 26, 9, 0, tzinfo=TPE),
        ))
        self.assertFalse(report["due"])
        self.assertEqual(source.calls, [])
        self.assertEqual(self.store.list_posts(), [])
        self.assertTrue(any("not due" in n for n in report["notes"]))

    def test_force_select_queues_pending_review_and_dry_run_previews_only_after_approval(self):
        source = FakeSource([cand("m1"), cand("m2"), cand("m3")])
        report = asyncio.run(run_due(
            self.store, self.settings, source, now=datetime(2026, 12, 26, 10, 0, tzinfo=TPE),
            force=True, dry_run=True,
        ))
        self.assertTrue(report["forced"])
        self.assertEqual(source.calls, [30])
        self.assertEqual(len(report["selected"]), 3)
        posts = self.store.list_posts(status="pending_review")
        self.assertEqual(len(posts), 3)
        self.assertEqual({p.platform for p in posts}, {"threads", "instagram", "facebook"})
        self.assertEqual(len({p.meme_id for p in posts}), 3)  # distinct across platforms
        self.assertEqual(report["publish"]["threads"]["due"], 0)
        # Approve threads post, then dry-run preview should show payload.
        threads_post = self.store.list_posts(platform="threads")[0]
        from social.publisher import approve_post
        approve_post(self.store, threads_post.id, now=datetime(2026, 12, 26, 10, 5, tzinfo=TPE))
        r2 = asyncio.run(run_due(
            self.store, self.settings, source, now=datetime(2026, 12, 26, 10, 10, tzinfo=TPE),
            force=True, dry_run=True,
        ))
        self.assertIn("already has a slot", " ".join(r2["notes"]))
        self.assertEqual(r2["publish"]["threads"]["dry_run_preview"], 1)
        self.assertEqual(self.store.get_post(threads_post.id).status, "approved")

    def test_auto_approve_and_repeat_run_no_duplicate(self):
        source = FakeSource([cand("m1"), cand("m2"), cand("m3")])
        report = asyncio.run(run_due(
            self.store, self.settings, source, now=datetime(2026, 12, 26, 20, 0, tzinfo=TPE),
            force=True, dry_run=True, auto_approve=True,
        ))
        self.assertEqual(len(report["selected"]), 3)
        statuses = {p.status for p in self.store.list_posts()}
        self.assertEqual(statuses, {"approved"})
        # Repeat same day: active slots skip selection, dry-run previews still there.
        report2 = asyncio.run(run_due(
            self.store, self.settings, source, now=datetime(2026, 12, 26, 20, 5, tzinfo=TPE),
            force=True, dry_run=True, auto_approve=True,
        ))
        self.assertEqual(len(self.store.list_posts()), 3)
        self.assertEqual(report2["selected"], [])
        self.assertEqual(report2["publish"]["threads"]["dry_run_preview"], 1)

    def test_empty_candidates_no_error(self):
        source = FakeSource([])
        report = asyncio.run(run_due(
            self.store, self.settings, source, now=datetime(2026, 12, 26, 20, 0, tzinfo=TPE),
            force=True, dry_run=True,
        ))
        self.assertEqual(report["selected"], [])
        self.assertEqual(self.store.list_posts(), [])
        self.assertTrue(all(s["chosen_meme_id"] is None for s in report["selection"]))

    def test_source_failure_reported(self):
        source = FakeSource(exc=RuntimeError("no db"))
        report = asyncio.run(run_due(
            self.store, self.settings, source, now=datetime(2026, 12, 26, 20, 0, tzinfo=TPE),
            force=True, dry_run=True,
        ))
        self.assertTrue(any("candidate fetch failed" in n for n in report["notes"]))
        self.assertEqual(self.store.list_posts(), [])

    def test_records_run_rows(self):
        source = FakeSource([cand("m1")])
        asyncio.run(run_due(
            self.store, self.settings, source, now=datetime(2026, 12, 26, 20, 0, tzinfo=TPE),
            force=True, dry_run=True,
        ))
        runs = self.store.list_runs()
        self.assertEqual(len(runs), 3)
        self.assertTrue(all(r["dry_run"] == 1 for r in runs))


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = str(Path(self.tmp.name) / "queue.db")
        self.store = QueueStore(self.db)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _run(self, argv, env=None):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv, env={} if env is None else env)
        return code, out.getvalue(), err.getvalue()

    def test_check_credentials_reports_names_only(self):
        env = {
            "THREADS_USER_ID": "uid-present",
            "THREADS_ACCESS_TOKEN": "super-secret-threads-token",
            "IG_ACCESS_TOKEN": "super-secret-ig-token",
        }
        code, out, err = self._run(["check-credentials", "--db", self.db], env=env)
        self.assertEqual(code, 0, err)
        self.assertIn("THREADS_USER_ID", out)
        self.assertIn("THREADS_ACCESS_TOKEN", out)
        self.assertIn("IG_ACCESS_TOKEN", out)
        self.assertIn("FB_PAGE_ID", out)
        self.assertIn("FB_PAGE_ACCESS_TOKEN", out)
        self.assertNotIn("super-secret-threads-token", out)
        self.assertNotIn("super-secret-ig-token", out)
        self.assertNotIn("uid-present", out)
        # JSON output also never contains secret values.
        code, out_json, _ = self._run(["check-credentials", "--db", self.db, "--json"], env=env)
        self.assertEqual(code, 0)
        data = json.loads(out_json)
        self.assertFalse(data["all_complete"])
        self.assertTrue(data["platforms"]["threads"]["complete"])
        self.assertEqual(data["platforms"]["instagram"]["missing"], ["IG_USER_ID"])
        self.assertNotIn("super-secret", out_json)

    def test_publish_live_requires_both_flag_and_env_ack(self):
        self.store.add_post(SocialPost(
            id="p1", platform="threads", meme_id="m1", meme_phash="ph_m1",
            run_date=datetime(2026, 12, 26).date(), status="approved",
            caption="c", image_url="https://pub.test/m1.jpg",
            target_url="https://tw-meme.com/meme/m1", idempotency_key="threads:m1",
        ))
        self.store.close()
        code, out, err = self._run(
            ["publish", "--db", self.db, "--live", "--now", "2026-12-26T20:00:00+08:00"],
            env={},
        )
        self.assertEqual(code, 2)
        self.assertIn("--ack-live", err)
        self.store = QueueStore(self.db)
        self.assertEqual(self.store.get_post("p1").status, "approved")
        code, out, err = self._run(
            ["publish", "--db", self.db, "--live", "--ack-live",
             "--now", "2026-12-26T20:00:00+08:00"],
            env={},
        )
        self.assertEqual(code, 2)
        self.assertIn("SOCIAL_LIVE_PUBLISH_ACK", err)
        self.store = QueueStore(self.db)
        self.assertEqual(self.store.get_post("p1").status, "approved")

    def test_publish_dry_run_default_and_approved_preview(self):
        self.store.add_post(SocialPost(
            id="p1", platform="facebook", meme_id="m1", meme_phash="ph_m1",
            run_date=datetime(2026, 12, 26).date(), status="approved",
            caption="c", image_url="https://pub.test/m1.png",
            target_url="https://tw-meme.com/meme/m1", idempotency_key="facebook:m1",
        ))
        self.store.close()
        code, out, err = self._run(
            ["publish", "--db", self.db, "--now", "2026-12-26T20:00:00+08:00", "--json"],
            env={},
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["mode"], "dry-run")
        self.assertEqual(data["results"]["facebook"]["dry_run_preview"], 1)
        payload = data["results"]["facebook"]["items"][0]["payload"]
        self.assertEqual(payload["calls"][0]["form"]["published"], "true")
        self.assertIn("missing_credentials", data["results"]["facebook"]["items"][0])
        self.store = QueueStore(self.db)
        self.assertEqual(self.store.get_post("p1").status, "approved")

    def test_empty_queue_run_due_and_summary(self):
        self.store.close()
        code, out, err = self._run(
            ["run-due", "--db", self.db, "--dry-run", "--force", "--skip-select",
             "--now", "2026-12-26T23:00:00+08:00", "--json"],
            env={},
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["selected"], [])
        self.assertEqual(data["publish"]["threads"]["due"], 0)
        code, out, err = self._run(
            ["summary", "--db", self.db, "--json"],
            env={"THREADS_USER_ID": "x", "THREADS_ACCESS_TOKEN": "secret-value-should-hide"},
        )
        self.assertEqual(code, 0, err)
        self.assertNotIn("secret-value-should-hide", out)
        summary = json.loads(out)
        self.assertEqual(summary["queue"]["total"], 0)
        self.assertTrue(summary["credentials"]["live_ack_present"] is False)

    def test_review_list_and_invalid_transition_exit_code(self):
        self.store.add_post(SocialPost(
            id="p1", platform="threads", meme_id="m1", meme_phash="ph_m1",
            run_date=datetime(2026, 12, 26).date(), status="pending_review",
            caption="c", image_url="https://pub.test/m1.jpg",
            target_url="https://tw-meme.com/meme/m1", idempotency_key="threads:m1",
        ))
        self.store.close()
        code, out, err = self._run(["review", "list", "--db", self.db, "--json"], env={})
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["count"], 1)
        code, out, err = self._run(
            ["review", "approve", "p1", "--db", self.db, "--now", "2026-12-26T20:00:00+08:00"],
            env={},
        )
        self.assertEqual(code, 0, err)
        code, out, err = self._run(
            ["review", "approve", "p1", "--db", self.db, "--now", "2026-12-26T20:00:00+08:00"],
            env={},
        )
        self.assertEqual(code, 0, err)  # approving an already-approved post is idempotent
        code, out, err = self._run(
            ["review", "reject", "p1", "--db", self.db, "--reason", "主觀不適合"],
            env={},
        )
        self.assertEqual(code, 0, err)
        code, out, err = self._run(["review", "approve", "p1", "--db", self.db], env={})
        self.assertEqual(code, 2)
        self.assertIn("cannot approve", err)

    def test_live_and_dry_run_mutually_exclusive(self):
        code, out, err = self._run(
            ["publish", "--db", self.db, "--live", "--dry-run"], env={},
        )
        self.assertEqual(code, 2)
        self.assertIn("mutually exclusive", err)


if __name__ == "__main__":
    unittest.main()
