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
        self.assertFalse(res.strong_meme_signal)
        res2 = classify({"title": "同事傳來的圖", "description": "笑死", "tags": ["遊戲截圖"]})
        self.assertTrue(res2.meme_signal)
        self.assertTrue(res2.strong_meme_signal)
        self.assertTrue(res2.low_meme_format)

    def test_strong_signal_requires_real_meme_tag_not_reaction_tag(self):
        res = classify({"title": "上班好累", "tags": ["反應圖"]})
        self.assertTrue(res.meme_signal)
        self.assertFalse(res.strong_meme_signal)
        res2 = classify({"title": "上班好累", "tags": ["反應圖", "搞笑"]})
        self.assertTrue(res2.strong_meme_signal)
        res3 = classify({"title": "這圖有梗", "tags": ["職場"]})
        self.assertTrue(res3.strong_meme_signal)

    def test_low_meme_title_and_tags_detected(self):
        for title, tags in (
            ("本週排行榜", ["反應圖"]),
            ("人氣投票開始", ["反應圖"]),
            ("抽卡結果", ["反應圖"]),
            ("商店頁面截圖", ["反應圖"]),
            ("普通標題", ["反應圖", "卡池"]),
            ("普通標題", ["反應圖", "數據圖表"]),
            ("普通標題", ["反應圖", "影片截圖"]),
            ("普通標題", ["遊戲梗圖", "遊戲功能介紹"]),
            ("普通標題", ["反應圖", "遊戲"]),
            ("普通標題", ["反應圖", "開箱"]),
            ("普通標題", ["反應圖", "語錄"]),
            ("普通標題", ["反應圖", "障礙者手帳"]),
        ):
            res = classify({"title": title, "tags": tags})
            self.assertTrue(res.low_meme_format, (title, tags))

    def test_compound_tags_split_and_substrings_not_strong(self):
        combined = classify({"title": "日常", "tags": ["反差、誇張、迷因、吐槽、偽裝"]})
        self.assertTrue(combined.strong_meme_signal)
        noise = classify({"title": "日常", "tags": ["迷因角色", "惡魔"]})
        self.assertFalse(noise.strong_meme_signal)
        self.assertFalse(noise.low_meme_format)
        game = classify({"title": "遊戲介紹", "tags": ["遊戲梗圖", "遊戲功能介紹"]})
        self.assertFalse(game.strong_meme_signal)
        self.assertTrue(game.low_meme_format)

    def test_raw_comic_without_core_meme_tag_is_low_format(self):
        raw = classify({
            "title": "[閒聊] 漫畫第215話",
            "description": "一張黑白漫畫分鏡，描繪了故事背景",
            "tags": ["漫畫分鏡", "反應圖", "廚師"],
        })
        self.assertTrue(raw.low_meme_format)
        funny = classify({
            "title": "同事的圖",
            "description": "一張四格漫畫，展現誤解與笑點",
            "tags": ["漫畫", "搞笑", "迷因"],
        })
        self.assertFalse(funny.low_meme_format)
        self.assertTrue(funny.strong_meme_signal)

    def test_video_screenshot_and_social_post_low_format(self):
        bili = classify({
            "title": "[閒聊] 石內卜這個表情",
            "ocr_text": "岩罗Crv bilibili 沈内普 Shanepp.",
            "tags": ["搞笑", "反應圖"],
        })
        self.assertTrue(bili.meme_signal)
        self.assertTrue(bili.low_meme_format)
        tweet = classify({
            "title": "[閒聊] 推特又被網暴了",
            "ocr_text": "翻譯自西班牙文",
            "tags": ["反應圖"],
        })
        self.assertTrue(tweet.low_meme_format)
        doc = classify({
            "title": "[閒聊] 今天",
            "ocr_text": "身體障害者手帳",
            "tags": ["反應圖", "搞笑"],
        })
        self.assertTrue(doc.low_meme_format)

    def test_reaction_tag_with_ocr_punchline_is_strong(self):
        res = classify({
            "title": "[閒聊] 今天",
            "ocr_text": "把錢還我，老夫不玩了",
            "tags": ["反應圖", "憤怒"],
        })
        self.assertTrue(res.strong_meme_signal)
        self.assertFalse(res.low_meme_format)

    def test_hashtags_controlled_and_no_risk_labels(self):
        tags = hashtags({
            "title": "上班好累",
            "tags": ["反應圖", "職場", "18+", "少女", "日常"],
        }, max_tags=5)
        self.assertEqual(tags[0], "台灣迷因")
        self.assertLessEqual(len(tags), 5)
        self.assertEqual(len(tags), len(set(tags)))
        self.assertNotIn("18+", tags)
        self.assertNotIn("少女", tags)


class CaptionTests(unittest.TestCase):
    def test_caption_uses_only_real_fields_and_link(self):
        c = make_candidate(ocr_text=None, description=None)
        caption = build_caption(c, "threads", "https://tw-meme.com")
        self.assertTrue(caption.startswith("上班好累"))
        self.assertNotIn("「", caption)
        # Threads: one-line hook + direct link only, no hashtags, no CTA copy
        self.assertEqual(caption, "上班好累\nhttps://tw-meme.com/meme/m1")
        self.assertNotIn("#", caption)
        self.assertNotIn("看更多迷因", caption)

    def test_missing_ocr_and_description_omitted_not_invented(self):
        c = make_candidate(ocr_text="", description="")
        caption = build_caption(c, "instagram", "https://tw-meme.com/")
        self.assertNotIn("None", caption)
        self.assertIn("連結在個人檔案", caption)

    def test_ai_description_and_ocr_omitted_from_caption(self):
        c = make_candidate(ocr_text="今天不想上班", description="週一症候群")
        caption = build_caption(c, "facebook", "https://tw-meme.com")
        self.assertNotIn("週一症候群", caption)
        self.assertNotIn("今天不想上班", caption)
        self.assertTrue(caption.startswith("上班好累"))
        # Facebook: link goes in first comment, not in caption
        self.assertNotIn("https://tw-meme.com/meme/m1", caption)
        self.assertIn("#台灣迷因", caption)

    def test_platform_limits_and_short_caption(self):
        long_title = "很長的標題" * 200
        c = make_candidate(title=long_title, description="說明" * 100, ocr_text="字" * 100,
                           tags=["反應圖", "職場"])
        # Threads: keeps direct link + punchy one-liner
        cap = build_caption(c, "threads", "https://tw-meme.com")
        self.assertLessEqual(len(cap), 500, "threads")
        self.assertIn("https://tw-meme.com/meme/m1", cap)
        self.assertNotIn("#", cap)
        self.assertNotIn("看更多迷因", cap)
        # Instagram: link in bio format
        cap = build_caption(c, "instagram", "https://tw-meme.com")
        self.assertLessEqual(len(cap), 2200, "instagram")
        self.assertIn("連結在個人檔案", cap)
        # Facebook: link moved to first comment, no link in caption
        cap = build_caption(c, "facebook", "https://tw-meme.com")
        self.assertLessEqual(len(cap), 63206, "facebook")
        self.assertNotIn("https://tw-meme.com/meme/m1", cap)
        self.assertIn("#台灣迷因", cap)
        self.assertIn("#職場", cap)
        self.assertIn("#反應圖", cap)
        self.assertIn("#迷因", cap)
        self.assertNotIn("連結在個人檔案", cap)
        self.assertEqual(set(build_captions(c, "https://tw-meme.com")), {"threads", "instagram", "facebook"})

    def test_threads_caption_drops_hashtags_and_cta(self):
        c = make_candidate(title="當你發現今天星期五 #上班 #迷因", tags=["反應圖", "職場"])
        cap = build_caption(c, "threads", "https://tw-meme.com/")
        self.assertEqual(cap.count("\n"), 1)
        self.assertEqual(cap.split("\n")[0], "當你發現今天星期五")
        self.assertEqual(cap.split("\n")[1], "https://tw-meme.com/meme/m1")
        self.assertNotIn("#", cap)
        self.assertNotIn("看更多迷因", cap)

    def test_clean_title_strips_prefix(self):
        self.assertEqual(clean_title("[公告] 噪音"), "噪音")
        self.assertEqual(clean_title("[閒聊] Re: 笑死"), "笑死")
        self.assertEqual(clean_title(""), "今日迷因")


if __name__ == "__main__":
    unittest.main()
