"""End-to-end simulation of the three-platform social posting flow.

Uses a temporary SQLite database and a scripted fake transport that mirrors the
official Meta container states (Threads status, Instagram status_code).  It
never calls the network and never touches the production queue file.

Run:  python -m social.simulate [--json]
Exit code 0 only when every scenario passes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Settings
from .models import Candidate, SocialPost
from .neon_source import CandidateFetch
from .platforms.base import HttpTransportError, make_test_media
from .publisher import Publisher, approve_post
from .scheduler import run_due
from .store import QueueStore

TPE = timezone(timedelta(hours=8))
FULL_ENV = {
    "THREADS_USER_ID": "sim-threads-user",
    "THREADS_ACCESS_TOKEN": "sim-threads-token",
    "IG_USER_ID": "sim-ig-user",
    "IG_ACCESS_TOKEN": "sim-ig-token",
    "FB_PAGE_ID": "sim-page-id",
    "FB_PAGE_ACCESS_TOKEN": "sim-page-token",
}


class FakeSource:
    def __init__(self, candidates):
        self.candidates = candidates
        self.calls = 0

    async def fetch_candidates(self, recent_days=30):
        self.calls += 1
        return CandidateFetch(
            candidates=self.candidates, window="simulation", recent_days=recent_days,
            rows_returned=len(self.candidates),
            rows_scanned_all_image_cached=len(self.candidates),
            notes=["synthetic simulation candidates (no network)"],
        )


class SimulationTransport:
    """Scripted official-API stand-in for Threads, Instagram and Facebook."""

    def __init__(self, *, ig_always_published: bool = False):
        self.calls = {
            "get_bytes": 0,
            "threads_create": 0,
            "threads_publish": 0,
            "threads_status": 0,
            "ig_create": 0,
            "ig_publish": 0,
            "ig_status": 0,
            "fb_photos": 0,
            "fb_comments": 0,
        }
        self.urls: list[str] = []
        self.ig_always_published = ig_always_published
        self.threads_checks = 0
        self.ig_checks = 0

    def get_bytes(self, url, timeout, max_bytes=16 * 1024 * 1024):
        self.calls["get_bytes"] += 1
        fmt = "png" if url.split("?")[0].lower().endswith(".png") else "jpeg"
        body = make_test_media(800, 600, fmt)
        return {
            "status": 200,
            "content_type": "image/png" if fmt == "png" else "image/jpeg",
            "content_length": str(len(body)),
            "bytes": body,
            "truncated": False,
        }

    def head(self, url, timeout):
        return {"status": 200, "content_type": "image/jpeg", "content_length": "1234"}

    def post_form(self, url, data, timeout):
        self.urls.append(url)
        if url.endswith("/threads"):
            self.calls["threads_create"] += 1
            return {"id": "thc-1"}
        if url.endswith("/threads_publish"):
            self.calls["threads_publish"] += 1
            if data.get("creation_id") != "thc-1":
                raise HttpTransportError(400, '{"error":{"message":"unknown container"}}')
            return {"id": "th-post-1"}
        if url.endswith("/media"):
            self.calls["ig_create"] += 1
            return {"id": "igc-1"}
        if url.endswith("/media_publish"):
            self.calls["ig_publish"] += 1
            if data.get("creation_id") != "igc-1":
                raise HttpTransportError(400, '{"error":{"message":"unknown container"}}')
            return {"id": "ig-post-1"}
        if url.endswith("/photos"):
            self.calls["fb_photos"] += 1
            return {"id": "fb-photo-1", "post_id": "sim-page-id_1"}
        if url.endswith("/comments"):
            # FB first comment: POST /{page_post_id}/comments -> comment id.
            self.calls["fb_comments"] += 1
            return {"id": f"fb-comment-{self.calls['fb_comments']}"}
        raise AssertionError(f"unexpected POST {url}")

    def get_json(self, url, timeout):
        self.urls.append(url)
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        if "/thc-" in parsed.path:
            self.calls["threads_status"] += 1
            assert qs.get("fields") == ["status,error_message"], qs
            self.threads_checks += 1
            # First publish attempt sees IN_PROGRESS for all max checks (5).
            if self.threads_checks <= 5:
                return {"status": "IN_PROGRESS"}
            return {"status": "FINISHED"}
        if "/igc-" in parsed.path:
            self.calls["ig_status"] += 1
            assert qs.get("fields") == ["status_code,status"], qs
            self.ig_checks += 1
            if self.ig_always_published:
                return {"status_code": "PUBLISHED", "status": "Published"}
            if self.ig_checks == 1:
                return {"status_code": "IN_PROGRESS", "status": "In Progress"}
            return {"status_code": "FINISHED", "status": "Finished"}
        if qs.get("fields") == ["access_token"]:
            # Facebook Page access-token resolution from the Page edge.
            return {"id": "sim-page-id", "access_token": "sim-page-token"}
        raise AssertionError(f"unexpected GET {url}")


def sim_candidates(now: datetime, prefix: str = "sim") -> list[Candidate]:
    rows = []
    for i in range(1, 9):
        rows.append(Candidate(
            id=f"{prefix}-m{i}",
            platform="ptt",
            source_url=f"https://example.test/post/{prefix}-{i}",
            media_url=f"https://example.test/raw/{prefix}-{i}.jpg",
            cached_url=f"https://pub.test/{prefix}-{i}.jpg",
            media_type="image",
            title=f"[閒聊] 同事傳來的迷因 {i}",
            ocr_text="不想上班",
            description="週一症候群搞笑反應圖",
            tags=["反應圖", "職場", "搞笑"],
            like_count=10 + i,
            share_count=0,
            comment_count=0,
            trending_score=0,
            fetched_at=now - timedelta(days=2),
            phash=f"ph_{prefix}_{i}",
        ))
    return rows


def sim_post(post_id: str, platform: str, meme_id: str, run_date, status: str = "approved",
             **overrides) -> SocialPost:
    data = dict(
        id=post_id, platform=platform, meme_id=meme_id, meme_phash=f"ph_{meme_id}",
        run_date=run_date, status=status, caption="迷因測試\nhttps://tw-meme.com/meme/" + meme_id,
        image_url=f"https://pub.test/{meme_id}.jpg",
        target_url=f"https://tw-meme.com/meme/{meme_id}",
        idempotency_key=f"{platform}:{meme_id}", max_attempts=3,
        meta={"title": "測試"},
    )
    data.update(overrides)
    return SocialPost(**data)


async def _scenario_main_flow(tmp: Path, results: list, settings_base: Settings):
    now = datetime(2026, 12, 27, 20, 0, tzinfo=TPE)
    db = tmp / "main.db"
    store = QueueStore(db)
    settings = Settings(
        sqlite_path=str(db),
        container_poll_initial_wait_seconds=30,
        container_poll_interval_seconds=60,
        container_poll_max_checks=5,
        container_poll_timeout_seconds=300,
        per_platform_per_day=1,
        retry_base_seconds=60,
    )
    transport = SimulationTransport()
    simulated_waits: list[float] = []
    publisher = Publisher(
        store, settings, env=FULL_ENV, transport=transport, sleep=simulated_waits.append,
    )
    source = FakeSource(sim_candidates(now))
    try:
        # 1. Selection only queues pending_review; nothing posts.
        r_select = await run_due(
            store, settings, source, now=now, dry_run=False, force=True,
            publisher=publisher,
        )
        pending = store.list_posts(status="pending_review")
        results.append({
            "name": "select_requires_manual_review",
            "ok": len(pending) == 3 and transport.calls["fb_photos"] == 0
                  and transport.calls["threads_create"] == 0,
            "detail": {
                "pending_review": len(pending),
                "platforms": sorted(p.platform for p in pending),
                "distinct_memes": len({p.meme_id for p in pending}),
                "notes": r_select["notes"],
            },
        })
        for post in pending:
            approve_post(store, post.id, now=now)

        # 2. First live publish: Threads polls IN_PROGRESS (retry, keeps container),
        #    Instagram polls IN_PROGRESS then FINISHED, Facebook single-step.
        t1 = now + timedelta(minutes=1)
        pub1 = publisher.publish_due(("threads", "instagram", "facebook"), t1, dry_run=False)
        threads_post = [p for p in pending if p.platform == "threads"][0]
        results.append({
            "name": "container_polling_retry_keeps_container",
            "ok": (
                pub1["threads"]["retry_scheduled"] == 1
                and pub1["instagram"]["posted"] == 1
                and pub1["facebook"]["posted"] == 1
                and store.get_post(threads_post.id).status == "retry_wait"
                and store.get_post(threads_post.id).remote_container_id == "thc-1"
                and transport.calls["threads_status"] == 5
                and transport.calls["ig_status"] == 2
                and transport.calls["threads_publish"] == 0
                and simulated_waits == [30.0, 60.0, 60.0, 60.0, 60.0, 30.0, 60.0]
            ),
            "detail": {
                "threads": pub1["threads"]["retry_scheduled"],
                "instagram": pub1["instagram"]["posted"],
                "facebook": pub1["facebook"]["posted"],
                "container_kept": store.get_post(threads_post.id).remote_container_id,
                "simulated_wait_schedule_seconds": list(simulated_waits),
            },
        })

        # 3. Second attempt (after retry delay) reuses the container, status FINISHED,
        #    publishes once. No second container is created.
        waits_after_retry = list(simulated_waits)
        t2 = t1 + timedelta(seconds=61)
        pub2 = publisher.publish_due(("threads",), t2, dry_run=False)
        retry_waits = simulated_waits[len(waits_after_retry):]
        tp = store.get_post(threads_post.id)
        # 4. Repeat run does not publish again.
        calls_before = dict(transport.calls)
        pub3 = publisher.publish_due(("threads", "instagram", "facebook"), t2 + timedelta(minutes=5),
                                     dry_run=False)
        results.append({
            "name": "retry_reuses_container_and_no_duplicate_publish",
            "ok": (
                pub2["threads"]["posted"] == 1
                and tp.status == "posted" and tp.remote_post_id == "th-post-1"
                and tp.attempts == 2
                and transport.calls["threads_create"] == 1
                and transport.calls["threads_publish"] == 1
                and retry_waits == [30.0]
                and pub3["threads"]["due"] == 0 and pub3["instagram"]["due"] == 0
                and pub3["facebook"]["due"] == 0
                and transport.calls == calls_before
            ),
            "detail": {
                "threads_attempts": tp.attempts,
                "threads_create_calls": transport.calls["threads_create"],
                "threads_publish_calls": transport.calls["threads_publish"],
                "retry_wait_seconds_simulated": retry_waits,
                "repeat_run_due": 0,
            },
        })
        results.append({
            "name": "status_uses_official_fields",
            "ok": any("fields=status%2Cerror_message" in u for u in transport.urls)
                  and any("fields=status_code%2Cstatus" in u for u in transport.urls),
            "detail": {"official_status_fields_seen": True},
        })

        # 5. Crash recovery: row left in `publishing` past stale threshold becomes
        #    verify_required and is never auto-republished.
        stale = sim_post("sp_stale", "threads", "stale-meme", (now + timedelta(days=2)).date(),
                         status="publishing", remote_container_id="thc-999",
                         updated_at=now - timedelta(hours=2))
        assert store.add_post(stale)
        before = dict(transport.calls)
        rec = publisher.publish_due(("threads",), now + timedelta(days=2), dry_run=False)
        results.append({
            "name": "stale_publishing_recovered_as_verify_required",
            "ok": (
                rec["threads"]["recovered_stale"] == 1
                and store.get_post("sp_stale").status == "verify_required"
                and transport.calls == before
            ),
            "detail": {
                "recovered": rec["threads"]["recovered_stale"],
                "status": store.get_post("sp_stale").status,
            },
        })

        # 6. Concurrent claim on one post: exactly one connection wins.
        day3 = now + timedelta(days=3)
        roww = sim_post("sp_race", "threads", "race-meme", day3.date(), status="approved")
        assert store.add_post(roww)
        barrier = threading.Barrier(2)
        outcomes: list[bool] = []
        lock = threading.Lock()

        def claim_worker():
            conn = QueueStore(db)
            try:
                barrier.wait(timeout=5)
                ok = conn.claim_for_publish("sp_race", day3)
                with lock:
                    outcomes.append(ok)
            finally:
                conn.close()

        threads = [threading.Thread(target=claim_worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        results.append({
            "name": "concurrent_claim_single_winner",
            "ok": sorted(outcomes) == [False, True]
                  and store.get_post("sp_race").status == "publishing",
            "detail": {"claim_results": outcomes},
        })
    finally:
        store.close()

    # 7. Cross-day backlog: yesterday's pending_review blocks today's selection.
    db2 = tmp / "backlog.db"
    store2 = QueueStore(db2)
    try:
        day1 = datetime(2026, 12, 26, 20, 0, tzinfo=TPE)
        day2 = day1 + timedelta(days=1)
        assert store2.add_post(sim_post("sp_old", "threads", "old-meme", day1.date(),
                                        status="pending_review"))
        src2 = FakeSource(sim_candidates(day2, prefix="backlog"))
        r_back = await run_due(store2, Settings(sqlite_path=str(db2)), src2, now=day2,
                               dry_run=True, force=True, platforms=("threads",))
        results.append({
            "name": "cross_day_backlog_skips_selection",
            "ok": (
                len(store2.list_posts()) == 1
                and src2.calls == 0
                and any("cross-day backlog" in n for n in r_back["notes"])
            ),
            "detail": {"posts": len(store2.list_posts()), "notes": r_back["notes"]},
        })
    finally:
        store2.close()

    # 8. Daily cap: two approved posts due today, only one may publish per platform.
    db3 = tmp / "cap.db"
    store3 = QueueStore(db3)
    try:
        cap_now = datetime(2026, 12, 28, 20, 0, tzinfo=TPE)
        assert store3.add_post(sim_post("sp_cap1", "facebook", "cap1",
                                        (cap_now - timedelta(days=1)).date()))
        assert store3.add_post(sim_post("sp_cap2", "facebook", "cap2", cap_now.date()))
        cap_transport = SimulationTransport()
        cap_settings = Settings(sqlite_path=str(db3), per_platform_per_day=1)
        cap_pub = Publisher(store3, cap_settings, env=FULL_ENV, transport=cap_transport)
        cap_report = cap_pub.publish_due(("facebook",), cap_now, dry_run=False)["facebook"]
        results.append({
            "name": "daily_cap_defers_second_post",
            "ok": (
                cap_report["posted"] == 1
                and cap_report["deferred_daily_limit"] == 1
                and cap_transport.calls["fb_photos"] == 1
            ),
            "detail": {
                "posted": cap_report["posted"],
                "deferred": cap_report["deferred_daily_limit"],
                "fb_photos_calls": cap_transport.calls["fb_photos"],
            },
        })
    finally:
        store3.close()

    # 9. Missing credentials: blocked without claiming or calling network.
    db4 = tmp / "nocreds.db"
    store4 = QueueStore(db4)
    try:
        assert store4.add_post(sim_post("sp_nocreds", "threads", "nocreds",
                                        now.date(), status="approved"))
        t = SimulationTransport()
        pub = Publisher(store4, Settings(sqlite_path=str(db4)), env={}, transport=t)
        rep = pub.publish_due(("threads",), now, dry_run=False)["threads"]
        results.append({
            "name": "missing_credentials_blocked_no_claim",
            "ok": (
                rep["blocked_missing_credentials"] == 1
                and store4.get_post("sp_nocreds").status == "approved"
                and store4.get_post("sp_nocreds").attempts == 0
                and sum(t.calls.values()) == 0
            ),
            "detail": {"blocked": rep["blocked_missing_credentials"]},
        })
    finally:
        store4.close()

    # 10. Instagram container already PUBLISHED: never call media_publish again.
    db5 = tmp / "igpub.db"
    store5 = QueueStore(db5)
    try:
        assert store5.add_post(sim_post("sp_igpub", "instagram", "igpub",
                                        now.date(), status="approved"))
        tpub = SimulationTransport(ig_always_published=True)
        ig_waits: list[float] = []
        pub = Publisher(store5, Settings(sqlite_path=str(db5),
                                         container_poll_initial_wait_seconds=0,
                                         container_poll_interval_seconds=0,
                                         container_poll_max_checks=2),
                        env=FULL_ENV, transport=tpub, sleep=ig_waits.append)
        rep = pub.publish_due(("instagram",), now, dry_run=False)["instagram"]
        results.append({
            "name": "ig_published_container_not_republished",
            "ok": (
                rep["verify_required"] == 1
                and store5.get_post("sp_igpub").status == "verify_required"
                and tpub.calls["ig_publish"] == 0
                and tpub.calls["ig_status"] == 1
            ),
            "detail": {
                "status": store5.get_post("sp_igpub").status,
                "ig_publish_calls": tpub.calls["ig_publish"],
            },
        })
    finally:
        store5.close()


def run_simulation() -> dict:
    results: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="twmeme-social-sim-") as tmp:
        asyncio.run(_scenario_main_flow(Path(tmp), results, Settings()))
    return {
        "simulation": "three-platform official API flow (temp SQLite + scripted transport)",
        "network_calls": 0,
        "production_queue_touched": False,
        "ok": all(r["ok"] for r in results),
        "passed": sum(1 for r in results if r["ok"]),
        "total": len(results),
        "scenarios": results,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = run_simulation()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, default=str))
    else:
        print(f"simulation ok={report['ok']} passed={report['passed']}/{report['total']}")
        for item in report["scenarios"]:
            print(f"- [{'PASS' if item['ok'] else 'FAIL'}] {item['name']}")
            if not item["ok"]:
                print("    " + json.dumps(item["detail"], ensure_ascii=False, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
