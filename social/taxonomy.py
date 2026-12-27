"""Seven-category tag taxonomy and safety/content rules for social posting.

Calibrated against the production `public.memes` snapshot (13,337 rows,
2026-12-26) and the existing site filter in web/db.js / generate_static_pages.mjs.
The existing VLM tags are noisy (e.g. 18+ appears on 1,567 rows, hide-adult on
350, and 287 rows have no tags), so the seven categories are derived labels,
not a replacement for raw tags. Raw tags are kept in the queue metadata.

Categories (exactly seven):
  1. emotion        情緒
  2. context        情境
  3. character      角色／人物
  4. animal_object  動物／物件
  5. culture        ACG／流行文化
  6. format         內容型態
  7. risk           審核風險
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Keep in sync with EXCLUDE_TITLE_RE / EXPLICIT_RE / ADULT_TAG_RE in
# web/db.js and scripts/generate_static_pages.mjs. Social posting is stricter:
# risk patterns are checked against title, OCR, description and tags.
TITLE_RISK_RE = re.compile(
    r"公告|水桶|板規|版規|板務|菸害|處置|刪文|置底|色圖|正妹|寫真|黑絲|全裸|裸體|裸照|"
    r"色色|情色|成人|保險套|過夜|18禁|限制級|內衣|比基尼|泳裝|巨乳|爆乳|性愛|做愛|約砲|"
    r"援交|開房|女優|自慰|兔女郎|性感|內褲|胖次|乳|奶子|大奶|巨奶|扁奶|NSFW|少女|學生|"
    r"國中|高中|小學|未成年|蘿莉|(^|[^a-z])loli|幼|童|JK|制服|校服|萌妹|正太|兒童|小孩",
    re.IGNORECASE,
)
EXPLICIT_RE = re.compile(r"做愛|裸體|性愛|自慰|全裸|裸照", re.IGNORECASE)
ADULT_TAG_RE = re.compile(
    r"(^| )色圖|正妹|寫真|黑絲|色色|情色|成人|保險套|18禁|限制級|內衣|比基尼|泳裝|"
    r"巨乳|爆乳|約砲|援交|開房|女優|兔女郎|性感|內褲|胖次|奶子|大奶|巨奶|扁奶|蘿莉|"
    r"(^|[^a-z])loli|未成年|正太|NSFW",
    re.IGNORECASE,
)
# Tags that mark a row as risky even if the title looks harmless.
EXCLUDED_TAGS = {"18+", "hide-adult", "adult-reviewed"}

# Announcement / non-meme title prefixes. These are not "risk" per se, but
# they are not memes and should not enter the posting queue.
NON_MEME_TITLE_RE = re.compile(
    r"^\s*\[(公告|情報|新聞|活動|宣傳|贈送|販售|交易|徵才|招募|問卷|調查|公告|板務|"
    r"站務|更新|維護|停機|道歉|致謝|感謝)\]"
)

MEME_SIGNAL_TAGS = {
    "反應圖", "迷因", "梗圖", "搞笑", "自嘲", "吐槽", "顏藝", "幽默", "惡搞",
    "笑死", "好笑", "傻眼", "無言", "無奈", "崩潰", "廢文", "迷因圖", "梗",
}
MEME_SIGNAL_RE = re.compile(r"迷因|梗圖|反應圖|搞笑|笑死|吐槽|自嘲|顏藝|傻眼|無言|崩潰|梗")

# Non-meme content formats. These can still be funny screenshots, but they are
# penalized heavily and are not selected when real meme-signal rows exist.
LOW_MEME_FORMAT_TAGS = {"遊戲截圖", "動畫截圖", "宣傳海報", "活動宣傳", "遊戲介面", "遊戲畫面", "新聞"}


@dataclass(frozen=True)
class CategorySpec:
    key: str
    label: str
    keywords: tuple[str, ...]


CATEGORIES: tuple[CategorySpec, ...] = (
    CategorySpec("emotion", "情緒", (
        "驚訝", "開心", "高興", "崩潰", "傻眼", "無奈", "憤怒", "生氣", "火大", "不爽",
        "悲傷", "難過", "哭", "哭臉", "害羞", "疑惑", "問號", "尷尬", "煩躁", "興奮",
        "恐懼", "震驚", "厭世", "苦笑", "微笑", "得意", "緊張", "焦慮", "委屈", "心疼",
        "滿足", "治癒", "無語", "眼神死", "白眼", "發瘋", "慌張", "焦躁",
    )),
    CategorySpec("context", "情境", (
        "職場", "上班", "加班", "工作", "社畜", "同事", "老闆", "主管", "下班", "辭職",
        "校園", "學校", "同學", "考試", "上課", "作業", "日常", "生活", "感情", "戀愛",
        "單身", "家庭", "家人", "節慶", "聖誕", "過年", "新年", "週末", "深夜", "通勤",
        "用餐", "聚會", "睡", "起床", "購物", "天氣", "旅遊", "運動", "減肥", "遊戲",
        "辦公室", "深夜", "約會", "告白", "聊天", "社交",
    )),
    CategorySpec("character", "角色／人物", (
        "角色", "人物", "男性", "女性", "老夫", "老翁", "帥哥", "美女", "偶像",
        "VTuber", "虛擬主播", "貓耳", "女僕", "Q版", "主角", "反派", "英雄",
    )),
    CategorySpec("animal_object", "動物／物件", (
        "貓", "貓咪", "橘貓", "狗", "柴犬", "狗狗", "水豚", "兔", "鳥", "鴨", "熊", "動物",
        "寵物", "手機", "電腦", "鍵盤", "食物", "飲料", "車", "模型", "玩偶",
    )),
    CategorySpec("culture", "ACG／流行文化", (
        "動漫", "二次元", "動畫", "漫畫", "遊戲", "原神", "蔚藍檔案", "鳴潮", "芙莉蓮",
        "葬送的芙莉蓮", "吉伊卡哇", "Chiikawa", "Hololive", "VTuber", "漫威", "電影",
        "電視", "日漫", "韓劇", "偶像", "Pokemon", "寶可夢", "航海王", "鬼滅", "鋼彈",
        "假面騎士", "哈利波特", "星際大戰",
    )),
    CategorySpec("format", "內容型態", (
        "反應圖", "迷因", "梗圖", "迷因圖", "搞笑", "自嘲", "吐槽", "惡搞", "幽默",
        "表情包", "截圖", "漫畫分鏡", "對話框", "對話", "宣傳海報", "海報", "顏藝",
        "黑白漫畫", "遊戲截圖", "動畫截圖", "推特截圖", "新聞", "海報", "插畫",
    )),
    CategorySpec("risk", "審核風險", (
        "18+", "hide-adult", "adult-reviewed", "色圖", "正妹", "寫真", "黑絲", "裸",
        "色色", "情色", "成人", "保險套", "過夜", "18禁", "限制級", "內衣", "比基尼",
        "泳裝", "巨乳", "爆乳", "性愛", "做愛", "約砲", "援交", "開房", "女優", "自慰",
        "兔女郎", "性感", "內褲", "胖次", "奶子", "NSFW", "少女", "學生", "校服", "制服",
        "蘿莉", "未成年", "正太", "兒童", "小孩", "菸", "抽菸", "酒醉", "露點",
    )),
)

CATEGORY_KEYS = tuple(c.key for c in CATEGORIES)
CATEGORY_LABELS = {c.key: c.label for c in CATEGORIES}


@dataclass
class TaxonomyResult:
    labels: dict[str, list[str]] = field(default_factory=lambda: {k: [] for k in CATEGORY_KEYS})
    uncategorized: list[str] = field(default_factory=list)
    risk_hits: list[str] = field(default_factory=list)
    meme_signal: bool = False
    low_meme_format: bool = False

    @property
    def risk(self) -> bool:
        return bool(self.risk_hits)

    def as_dict(self) -> dict:
        return {
            "labels": self.labels,
            "uncategorized": self.uncategorized,
            "risk_hits": self.risk_hits,
            "meme_signal": self.meme_signal,
            "low_meme_format": self.low_meme_format,
        }


def _matches(text: str, keyword: str) -> bool:
    if not text:
        return False
    # Short latin keys such as JK/18+ are case-sensitive-ish tokens; Chinese
    # keywords use substring matching.
    if re.fullmatch(r"[A-Za-z0-9+]+", keyword):
        return re.search(rf"(?<![A-Za-z0-9]){re.escape(keyword)}(?![A-Za-z0-9])", text, re.IGNORECASE) is not None
    return keyword in text


def _fields(item: dict) -> tuple[str, str, str, str]:
    return (
        str(item.get("title") or ""),
        str(item.get("ocr_text") or ""),
        str(item.get("description") or ""),
        " ".join(str(t) for t in (item.get("tags") or [])),
    )


def risk_hits(item: dict) -> list[str]:
    """Return human-readable risk hits without exposing secrets/PII."""
    title, ocr, desc, tags_text = _fields(item)
    joined = " ".join((title, ocr, desc, tags_text))
    hits: list[str] = []
    tags = {str(t).strip() for t in (item.get("tags") or []) if str(t).strip()}
    for tag in sorted(tags & EXCLUDED_TAGS):
        hits.append(f"tag:{tag}")
    for name, regex, text in (
        ("title", TITLE_RISK_RE, title),
        ("ocr", TITLE_RISK_RE, ocr),
        ("description", TITLE_RISK_RE, desc),
        ("tags", ADULT_TAG_RE, tags_text),
        ("explicit", EXPLICIT_RE, joined),
    ):
        m = regex.search(text)
        if m:
            hits.append(f"{name}:{m.group(0)}")
    return hits


def classify(item: dict) -> TaxonomyResult:
    result = TaxonomyResult()
    result.risk_hits = risk_hits(item)
    title, ocr, desc, tags_text = _fields(item)
    all_text = " ".join((title, ocr, desc, tags_text))

    # Raw tag classification: use each raw tag as a label candidate. We only
    # match against the tag text (not the whole OCR) to avoid noisy long text.
    raw_tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
    for tag in raw_tags:
        matched = False
        for spec in CATEGORIES:
            if any(_matches(tag, kw) for kw in spec.keywords):
                if tag not in result.labels[spec.key]:
                    result.labels[spec.key].append(tag)
                matched = True
        if not matched:
            result.uncategorized.append(tag)

    # Also scan title/description/OCR for risk keywords the raw tags missed.
    if not result.risk_hits:
        for name, text in (("title", title), ("ocr", ocr), ("description", desc)):
            m = TITLE_RISK_RE.search(text)
            if m:
                result.risk_hits.append(f"{name}:{m.group(0)}")

    result.meme_signal = bool(
        (set(raw_tags) & MEME_SIGNAL_TAGS) or MEME_SIGNAL_RE.search(title + " " + desc)
    )
    result.low_meme_format = bool(set(raw_tags) & LOW_MEME_FORMAT_TAGS)
    return result


def hashtags(item: dict, max_tags: int = 5) -> list[str]:
    """Build safe, controlled hashtags from the seven categories."""
    result = classify(item)
    tags: list[str] = ["台灣迷因"]
    for key in ("emotion", "context", "character", "animal_object", "culture", "format"):
        for label in result.labels[key]:
            cleaned = re.sub(r"[\s#]+", "", label)
            if not cleaned or len(cleaned) > 12:
                continue
            if TITLE_RISK_RE.search(cleaned) or cleaned in {"18+", "hide-adult", "adult-reviewed"}:
                continue
            if cleaned not in tags:
                tags.append(cleaned)
            if len(tags) >= max_tags:
                return tags
    if len(tags) < max_tags:
        tags.append("迷因")
    return tags[:max_tags]


def risk_free_text(text: str) -> bool:
    return not TITLE_RISK_RE.search(text or "")
