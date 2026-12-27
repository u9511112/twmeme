import unittest

from social.captions import build_caption, build_captions, clean_title
from social.models import Candidate
from social.taxonomy import (
    CATEGORIES,
    CATEGORY_KEYS,
    CATEGORY_LABELS,
    classify,
    hashtags,
    risk_hits,
)
from datetime import datetime, timezone


def make_candidate(**overrides):
    data = dict(
        id="m1",
        platform="ptt",
        source_url="https://example.test/post/1",
        media_url="https://example.test/raw.jpg",
        cached_url="https://pub.test/img/m1.jpg",
        media_type="image",
        title="[閒聊] 上班好累",
        ocr_text=None,
        description=None,
        tags=["反應圖", "職場", "原文"],
        like_count=10,
        share_count=0,
        comment_count=0,
        trending_score=0,
        fetched_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
    )
    data.update(overrides)
    return Candidate(**data)


class TaxonomyTests(unittest.TestCase):
    def test_exactly_seven_categories(self):
        self.assertEqual(len(CATEGORIES), 7)
        self.assertEqual(
            CATEGORY_KEYS,
            ("emotion", "context", "character", "animal_object", "culture", "format", "risk"),
        )
        self.assertEqual(len(CATEGORY_LABELS), 7)

    def test_classify_maps_raw_tags_and_unknown(self):
        result = classify({
            "title": "上班好累",
            "ocr_text": "",
            "description": "週五深夜",
            "tags": ["反應圖", "職場", "貓", "動漫", "搞笑", "驚訝", "奇怪新標籤"],
        })
        out = result.as_dict()
        self.assertEqual(set(out["labels"]), set(CATEGORY_KEYS))
        self.assertIn("反應圖", out["labels"]["format"])
        self.assertIn("職場", out["labels"]["context"])
        self.assertIn("貓", out["labels"]["animal_object"])
        self.assertIn("動漫", out["labels"]["culture"])
        self.assertIn("驚訝", out["labels"]["emotion"])
        self.assertIn("奇怪新標籤", out["uncategorized"])
        self.assertTrue(out["meme_signal"])
        self.assertFalse(out["risk_hits"])

    def test_risk_tags_and_text_are_flagged(self):
        self.assertIn("tag:18+", risk_hits({"title": "笑", "tags": ["18+"]}))
        self.assertIn("tag:hide-adult", risk_hits({"title": "笑", "tags": ["hide-adult"]}))
        self.assertIn("tag:adult-reviewed", risk_hits({"title": "笑", "tags": ["adult-reviewed"]}))
        self.assertTrue(classify({"title": "可愛少女", "tags": ["反應圖"]}).risk)
        self.assertTrue(classify({"title": "日常", "ocr_text": "學生制服", "tags": ["反應圖"]}).risk)
        self.assertTrue(classify({"title": "日常", "description": "色色", "tags": ["反應圖"]}).risk)
        self.assertFalse(classify({"title": "貓咪傻眼", "tags": ["反應圖"]}).risk)

    def test_low_meme_format_and_meme_signal(self):
        res = classify({"title": "遊戲畫面", "tags": ["遊戲截圖"]})
        self.assertTrue(res.low_meme_format)
        self.assertFalse(res.meme_signal)
        res2 = classify({"title": "同事傳來的圖", "description": "笑死", "tags": ["遊戲截圖"]})
        self.assertTrue(res2.meme_signal)

    def test_hashtags_controlled_and_no_risk_labels(self):
        tags = hashtags({
            "title": "上班好累",
            "tags": ["反應圖", "職場", "18+", "少女", "日常"],
        }, max_tags=5)
        self.assertEqual(tags[0], "台灣迷因")
        self.assertLessEqual(len(tags), 5)
        self.assertNotIn("18+", tags)
        self.assertNotIn("少女", tags)


class CaptionTests(unittest.TestCase):
    def test_caption_uses_only_real_fields_and_link(self):
        c = make_candidate(ocr_text=None, description=None)
        caption = build_caption(c, "threads", "https://tw-meme.com")
        self.assertTrue(caption.startswith("上班好累"))
        self.assertNotIn("「", caption)
        self.assertIn("https://tw-meme.com/meme/m1", caption)
        self.assertIn("#台灣迷因", caption)

    def test_missing_ocr_and_description_omitted_not_invented(self):
        c = make_candidate(ocr_text="", description="")
        caption = build_caption(c, "instagram", "https://tw-meme.com/")
        self.assertNotIn("None", caption)
        self.assertIn("https://tw-meme.com/meme/m1", caption)

    def test_present_ocr_and_description_included(self):
        c = make_candidate(ocr_text="今天不想上班", description="週一症候群")
        caption = build_caption(c, "facebook", "https://tw-meme.com")
        self.assertIn("週一症候群", caption)
        self.assertIn("「今天不想上班」", caption)

    def test_platform_limits_and_short_caption(self):
        long_title = "很長的標題" * 200
        c = make_candidate(title=long_title, description="說明" * 100, ocr_text="字" * 100,
                           tags=["反應圖", "職場"])
        for platform, limit in (("threads", 500), ("instagram", 2200), ("facebook", 63206)):
            cap = build_caption(c, platform, "https://tw-meme.com")
            self.assertLessEqual(len(cap), limit, platform)
            self.assertIn("https://tw-meme.com/meme/m1", cap)
        self.assertEqual(set(build_captions(c, "https://tw-meme.com")), {"threads", "instagram", "facebook"})

    def test_clean_title_strips_prefix(self):
        self.assertEqual(clean_title("[公告] 噪音"), "噪音")
        self.assertEqual(clean_title("[閒聊] Re: 笑死"), "笑死")
        self.assertEqual(clean_title(""), "今日迷因")


if __name__ == "__main__":
    unittest.main()
