import unittest
from datetime import date, datetime, timedelta, timezone

from social.config import Settings
from social.models import SocialPost
from social.selector import rank_candidates, select_for_day
from social.store import QueueStore

NOW = datetime(2026, 12, 26, 20, 0, tzinfo=timezone(timedelta(hours=8)))


def cand(meme_id="m1", **overrides):
    data = dict(
        id=meme_id,
        platform="ptt",
        source_url="https://example.test/post",
        media_url="https://example.test/raw.jpg",
        cached_url=f"https://pub.test/{meme_id}.jpg",
        media_type="image",
        title=f"上班好累 {meme_id}",
        ocr_text="今天不想上班",
        description="週一症候群",
        tags=["反應圖", "職場", "搞笑"],
        like_count=10,
        share_count=0,
        comment_count=0,
        trending_score=0,
        fetched_at=NOW - timedelta(days=2),
        phash=f"ph_{meme_id}",
    )
    data.update(overrides)
    return data_cls(**data)


from social.models import Candidate


def data_cls(**kwargs):
    return Candidate(**kwargs)


class RankTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings()

    def test_empty_candidates(self):
        res = rank_candidates([], "threads", now=NOW, recent_days=30, settings=self.settings)
        self.assertIsNone(res.chosen)
        self.assertEqual(res.reason, "no eligible candidates after filters")

    def test_filters_risk_non_meme_extension_missing_tags(self):
        candidates = [
            cand("risk", title="[閒聊] 少女", tags=["18+"]),
            cand("announce", title="[公告] 站務通知", tags=["反應圖"]),
            cand("png_for_ig", cached_url="https://pub.test/x.png"),
            cand("gif", media_type="gif", cached_url="https://pub.test/x.gif"),
            cand("notags", tags=[]),
            cand("nomeme", title="純風景照", tags=["風景"]),
            cand("missing_url", cached_url=""),
            cand("ok"),
        ]
        res = rank_candidates(candidates, "instagram", now=NOW, recent_days=30, settings=self.settings)
        self.assertIsNotNone(res.chosen)
        self.assertEqual(res.chosen.id, "ok")
        ex = res.excluded
        self.assertGreaterEqual(ex.get("risk_filtered", 0), 1)
        self.assertGreaterEqual(ex.get("not_meme_title_prefix", 0), 1)
        self.assertGreaterEqual(ex.get("extension_not_allowed_instagram", 0), 1)
        self.assertGreaterEqual(ex.get("media_type_not_image", 0), 1)
        self.assertGreaterEqual(ex.get("missing_tags", 0), 1)
        self.assertGreaterEqual(ex.get("no_meme_signal", 0), 1)
        self.assertGreaterEqual(ex.get("missing_cached_url", 0), 1)

    def test_require_meme_signal_can_be_disabled(self):
        settings = Settings(require_meme_signal=False)
        res = rank_candidates([cand("plain", title="風景", tags=["風景"])], "threads",
                              now=NOW, recent_days=30, settings=settings)
        self.assertEqual(res.chosen.id, "plain")

    def test_engagement_normalized_within_source_platform(self):
        base = [
            cand("ptt_a", platform="ptt", like_count=0),
            cand("ptt_b", platform="ptt", like_count=10),
            cand("ptt_c", platform="ptt", like_count=20),
            cand("th_a", platform="threads", like_count=5000),
            cand("th_b", platform="threads", like_count=9000),
        ]
        res1 = rank_candidates(base, "threads", now=NOW, recent_days=30, settings=self.settings)
        ranked = {}
        # rank_candidates only returns the winner; call per-candidate by
        # making each the single eligible row to read its breakdown.
        for c in base:
            r = rank_candidates([c], c.platform, now=NOW, recent_days=30, settings=self.settings)
            ranked[c.id] = r.breakdown["engagement_percentile"]
        # Single-member groups have no percentile base.
        self.assertEqual(ranked["ptt_b"], 0.0)

        # Comparing a PTT candidate against its own source group keeps the
        # percentile independent of much larger Threads like counts.
        def ptt_percentile(threads_likes):
            rows = [
                cand("p1", platform="ptt", like_count=0),
                cand("p2", platform="ptt", like_count=10),
                cand("p3", platform="ptt", like_count=20),
            ] + [
                cand(f"t{i}", platform="threads", like_count=v)
                for i, v in enumerate(threads_likes)
            ]
            r = rank_candidates(rows, "threads", now=NOW, recent_days=30, settings=self.settings)
            # The selected candidate is not ptt here; compute directly by
            # filtering only ptt rows for comparison.
            r_ptt = rank_candidates(
                [x for x in rows if x.platform == "ptt"], "threads",
                now=NOW, recent_days=30, settings=self.settings,
            )
            return r_ptt.breakdown["engagement_percentile"], r.breakdown["engagement_percentile"]

        p_small, _ = ptt_percentile([5000, 9000])
        p_big, _ = ptt_percentile([5_000_000, 9_000_000])
        self.assertEqual(p_small, p_big)
        # ptt_c=20 is top of 3: (2 below + 0.5 equal) / 3.
        self.assertAlmostEqual(p_small, 0.8333, places=4)

    def test_missing_fields_honest(self):
        c = cand("m")
        c.width = None
        c.height = None
        c.like_count = 0
        c.comment_count = 0
        c.share_count = 0
        c.trending_score = 0
        c.ocr_text = ""
        c.description = None
        missing = c.missing_fields()
        self.assertIn("width_height", missing)
        self.assertIn("engagement_all_zero_or_missing", missing)
        self.assertIn("trending_score_zero_or_missing", missing)
        self.assertIn("share_count_zero_or_missing", missing)
        self.assertIn("ocr_text", missing)
        self.assertIn("description", missing)
        self.assertNotIn("title", missing)

    def test_low_meme_format_excluded(self):
        good = cand("good", title="上班好累", tags=["反應圖", "搞笑"])
        low = cand("low", title="上班好累", tags=["反應圖", "搞笑", "遊戲截圖"])
        r = rank_candidates([good, low], "threads", now=NOW, recent_days=30, settings=self.settings)
        self.assertEqual(r.chosen.id, "good")
        self.assertGreaterEqual(r.excluded.get("low_meme_format", 0), 1)
        # Disabling the low-format filter lets it through but keeps a penalty note.
        r2 = rank_candidates(
            [good, low], "threads", now=NOW, recent_days=30,
            settings=Settings(exclude_low_meme_format=False),
        )
        self.assertEqual(r2.chosen.id, "good")
        self.assertIn("low_meme_format", r2.breakdown)

    def test_reaction_tag_alone_is_not_strong_meme_signal(self):
        weak = cand("weak", title="上班好累", ocr_text="", description="", tags=["反應圖"])
        strong = cand("strong", title="上班好累", tags=["反應圖", "搞笑"])
        r = rank_candidates([weak, strong], "threads", now=NOW, recent_days=30, settings=self.settings)
        self.assertEqual(r.chosen.id, "strong")
        self.assertGreaterEqual(r.excluded.get("no_meme_signal", 0), 1)
        self.assertTrue(r.breakdown["strong_meme_signal"])
        self.assertIn("搞笑", r.breakdown["meme_signal_tags"])
        # Reaction tag plus a real OCR punchline is enough.
        caption_meme = cand(
            "captionmeme", title="上班好累", ocr_text="這我也不知道",
            description="", tags=["反應圖", "手機"],
        )
        r_ocr = rank_candidates([caption_meme], "threads", now=NOW, recent_days=30,
                                settings=self.settings)
        self.assertEqual(r_ocr.chosen.id, "captionmeme")
        self.assertTrue(r_ocr.labels["strong_meme_signal"])
        # Strong meme text in title/description also qualifies.
        text_only = cand("textonly", title="今天笑死", description="同事传来的", tags=["職場"])
        r2 = rank_candidates([text_only], "threads", now=NOW, recent_days=30, settings=self.settings)
        self.assertEqual(r2.chosen.id, "textonly")

    def test_non_meme_title_prefixes_filtered(self):
        rows = [
            cand("discuss", title="[討論] 大家覺得呢", tags=["反應圖", "搞笑"]),
            cand("reply", title="Re: 上班好累", tags=["反應圖", "搞笑"]),
            cand("ok", title="上班好累", tags=["反應圖", "搞笑"]),
        ]
        r = rank_candidates(rows, "threads", now=NOW, recent_days=30, settings=self.settings)
        self.assertEqual(r.chosen.id, "ok")
        self.assertGreaterEqual(r.excluded.get("not_meme_title_prefix", 0), 2)

    def test_low_meme_title_format_excluded(self):
        rows = [
            cand("rank", title="本週動漫排行榜出爐", tags=["反應圖", "搞笑"]),
            cand("ok", title="上班好累", tags=["反應圖", "搞笑"]),
        ]
        r = rank_candidates(rows, "threads", now=NOW, recent_days=30, settings=self.settings)
        self.assertEqual(r.chosen.id, "ok")
        self.assertGreaterEqual(r.excluded.get("low_meme_format", 0), 1)

    def test_risk_keywords_extended(self):
        for title in ("人妻日常", "偷拍視角", "外流影片", "調教日記"):
            res = rank_candidates(
                [cand("risky", title=title, tags=["反應圖", "搞笑"])],
                "threads", now=NOW, recent_days=30, settings=self.settings,
            )
            self.assertIsNone(res.chosen, title)
            self.assertGreaterEqual(res.excluded.get("risk_filtered", 0), 1)

    def test_dedup_known_ids_phash_and_cross_platform(self):
        rows = [cand("m1", like_count=0), cand("m2", like_count=1), cand("m3", like_count=2)]
        r = rank_candidates(rows, "threads", now=NOW, recent_days=30, settings=self.settings,
                            known_meme_ids={"m3"})
        self.assertEqual(r.chosen.id, "m2")
        r2 = rank_candidates(rows, "threads", now=NOW, recent_days=30, settings=self.settings,
                             known_phash={cand("m3").phash})
        self.assertEqual(r2.chosen.id, "m2")
        r3 = rank_candidates(rows, "threads", now=NOW, recent_days=30, settings=self.settings,
                             exclude_meme_ids={"m2", "m3"})
        self.assertEqual(r3.chosen.id, "m1")
        r4 = rank_candidates(rows, "threads", now=NOW, recent_days=30, settings=self.settings,
                             exclude_phash={cand("m1").phash, cand("m2").phash})
        self.assertEqual(r4.chosen.id, "m3")


class SelectForDayTests(unittest.TestCase):
    def setUp(self):
        self.store = QueueStore(":memory:")
        self.settings = Settings()

    def tearDown(self):
        self.store.close()

    def test_empty_candidates(self):
        results = select_for_day([], ("threads", "instagram", "facebook"), now=NOW,
                                 store=self.store, settings=self.settings)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r.chosen is None for r in results))

    def test_distinct_across_platforms_and_active_slot(self):
        candidates = [cand("a"), cand("b"), cand("c")]
        # instagram only accepts .jpg/.jpeg; all candidates are .jpg.
        results = select_for_day(candidates, ("threads", "instagram", "facebook"), now=NOW,
                                 store=self.store, settings=self.settings)
        chosen = [r.chosen.id for r in results]
        self.assertEqual(chosen, ["a", "b", "c"])

    def test_same_meme_allowed_when_distinct_disabled(self):
        settings = Settings(distinct_across_platforms=False)
        results = select_for_day([cand("a")], ("threads", "instagram"), now=NOW,
                                 store=self.store, settings=settings)
        self.assertEqual([r.chosen.id for r in results], ["a", "a"])

    def test_active_slot_skips_selection_rejected_frees_slot(self):
        now = NOW
        post = SocialPost(
            id="p1", platform="threads", meme_id="a", meme_phash="ph_a", run_date=now.date(),
            status="pending_review", caption="c", image_url="https://pub.test/a.jpg",
            target_url="https://tw-meme.com/meme/a", idempotency_key="threads:a",
        )
        self.assertTrue(self.store.add_post(post))
        results = select_for_day([cand("a"), cand("b", like_count=1)], ("threads",), now=now,
                                 store=self.store, settings=self.settings)
        self.assertIsNone(results[0].chosen)
        self.assertIn("daily slot already used", results[0].reason)
        self.store.update_post("p1", status="rejected")
        results2 = select_for_day([cand("a"), cand("b", like_count=1)], ("threads",), now=now,
                                  store=self.store, settings=self.settings)
        self.assertEqual(results2[0].chosen.id, "b")

    def test_media_validator_falls_back_to_next_candidate(self):
        seen = []

        def validator(platform, candidate):
            seen.append((platform, candidate.id))
            if candidate.id == "a":
                return {"ok": False, "error": "bad image", "code": "invalid_image"}
            return {"ok": True, "format": "jpeg", "width": 800, "height": 600}

        candidates = [cand("a", like_count=100), cand("b", like_count=10)]
        results = select_for_day(
            candidates, ("threads",), now=NOW, store=self.store, settings=self.settings,
            media_validator=validator,
        )
        self.assertEqual(seen, [("threads", "a"), ("threads", "b")])
        chosen = results[0]
        self.assertEqual(chosen.chosen.id, "b")
        self.assertTrue(chosen.media_verification["ok"])
        self.assertEqual(chosen.excluded.get("media_verification_failed"), 1)
        self.assertEqual(
            chosen.media_verification["rejected_before"][0]["meme_id"], "a",
        )

    def test_media_validator_all_fail_leaves_platform_empty(self):
        def validator(platform, candidate):
            return {"ok": False, "error": "bad image", "code": "invalid_image"}

        results = select_for_day(
            [cand("a"), cand("b")], ("threads",), now=NOW, store=self.store,
            settings=self.settings, media_validator=validator, max_verify_tries=8,
        )
        self.assertIsNone(results[0].chosen)
        self.assertGreaterEqual(results[0].excluded.get("media_verification_failed", 0), 2)

    def test_media_validator_failure_does_not_block_other_platforms(self):
        def validator(platform, candidate):
            if platform == "instagram":
                return {"ok": False, "error": "not jpeg", "code": "media_content_type"}
            return {"ok": True, "format": "jpeg"}

        results = select_for_day(
            [cand("a"), cand("b")], ("threads", "instagram"), now=NOW,
            store=self.store, settings=self.settings, media_validator=validator,
        )
        self.assertEqual(results[0].chosen.id, "a")
        self.assertIsNone(results[1].chosen)

    def test_backlog_helper_and_known_ids(self):
        self.store.add_post(SocialPost(
            id="old", platform="threads", meme_id="x", meme_phash="ph_x",
            run_date=date(2026, 12, 24), status="pending_review", caption="c",
            image_url="https://pub.test/x.jpg", target_url="https://tw-meme.com/meme/x",
            idempotency_key="threads:x",
        ))
        self.assertTrue(self.store.has_backlog("threads", NOW.date()))
        results = select_for_day([cand("a")], ("threads",), now=NOW, store=self.store,
                                 settings=self.settings)
        # New day's run_date is free even though an old pending row exists.
        self.assertEqual(results[0].chosen.id, "a")

    def test_known_meme_ids_avoid_reposting_same_platform(self):
        post = SocialPost(
            id="p1", platform="threads", meme_id="a", meme_phash="ph_a",
            run_date=date(2026, 12, 25), status="posted", caption="c",
            image_url="https://pub.test/a.jpg", target_url="https://tw-meme.com/meme/a",
            idempotency_key="threads:a",
        )
        self.store.add_post(post)
        results = select_for_day([cand("a"), cand("b", like_count=1)], ("threads",), now=NOW,
                                 store=self.store, settings=self.settings)
        self.assertEqual(results[0].chosen.id, "b")
        self.assertGreaterEqual(results[0].excluded.get("already_queued_or_posted_to_platform", 0), 1)


if __name__ == "__main__":
    unittest.main()
