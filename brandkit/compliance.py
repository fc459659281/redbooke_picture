"""合规检查：广告法极限词 + 化妆品功效宣称。

为什么值得单独做：这是**纯规则、零模型成本、可离线跑**的一环，而且是这个项目里
唯一能防止"图做得很好看但发出去被限流"的东西。小红书对护肤品功效宣称管得很细，
品牌方也会投诉。

**命中只标红，不自动改。** "美白""修护"这类词在化妆品里既可能是产品名的一部分
（必须写真名）也可能是违规宣称，机器分不清，得你来判断。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 《广告法》第九条明令禁止的极限词（摘其常见者）
ABSOLUTE = (
    "国家级", "世界级", "最高级", "最佳", "最好", "最优", "最先进", "最新技术", "最新科学",
    "最便宜", "最流行", "最受欢迎", "第一品牌", "销量第一", "排名第一", "全国第一", "全球第一",
    "唯一", "独一无二", "绝无仅有", "史无前例", "前无古人", "顶级", "极品", "首个", "首家",
    "冠军", "王牌", "领导品牌", "领袖品牌", "百分百", "100%", "纯天然", "无任何副作用",
    "绝对", "永恒", "万能", "包治百病",
)

# 化妆品/保健品的高风险功效宣称
EFFICACY = (
    "美白", "祛斑", "淡斑", "抗衰", "抗皱", "除皱", "祛痘", "消炎", "抗敏", "脱敏",
    "修复", "修护", "再生", "生发", "丰胸", "减肥", "瘦身", "降脂", "降血压", "降血糖",
    "治疗", "根治", "痊愈", "药效", "医用", "处方", "抗生素", "激素",
    "换肤", "排毒", "杀菌", "抑菌", "抗病毒",
)

# 医疗器械/药品口吻
MEDICAL = ("疗效", "疗程", "适应症", "临床验证", "药监局认证", "医院同款")

CATEGORIES = {
    "极限词": ABSOLUTE,
    "功效宣称": EFFICACY,
    "医疗口吻": MEDICAL,
}


@dataclass
class Hit:
    category: str
    word: str
    where: str
    context: str

    def as_dict(self) -> dict:
        return {"category": self.category, "word": self.word,
                "where": self.where, "context": self.context}


def _fields(content: dict) -> list[tuple[str, str]]:
    """把 content 摊平成 (字段路径, 文本)。"""
    out: list[tuple[str, str]] = []

    def add(path: str, text) -> None:
        if isinstance(text, str) and text.strip():
            out.append((path, text))

    brand = content.get("brand") or {}
    add("brand.name", brand.get("name"))
    add("brand.cover_label", brand.get("cover_label"))
    add("brand.cover_title", brand.get("cover_title"))

    story = content.get("story") or {}
    add("story.heading", story.get("heading"))
    add("story.text", story.get("text"))

    timeline = content.get("timeline") or {}
    for i, node in enumerate(timeline.get("nodes") or []):
        add(f"timeline.nodes.{i}.title", node.get("title"))
        add(f"timeline.nodes.{i}.desc", node.get("desc"))

    for pi, page in enumerate(((content.get("products") or {}).get("pages")) or []):
        add(f"products.pages.{pi}.heading", page.get("heading"))
        for ii, item in enumerate(page.get("items") or []):
            add(f"products.pages.{pi}.items.{ii}.name", item.get("name"))
    return out


def check(content: dict, extra_words: list[str] | None = None) -> list[dict]:
    """扫一遍内容，返回命中清单。命中不自动改，交给人工判断。"""
    categories = dict(CATEGORIES)
    if extra_words:
        categories["自定义"] = tuple(extra_words)

    hits: list[Hit] = []
    for path, text in _fields(content):
        for category, words in categories.items():
            for word in words:
                idx = text.find(word)
                if idx < 0:
                    continue
                # 产品名里的功效词是产品真名，仍要标出来但要能看出上下文
                start = max(0, idx - 12)
                context = text[start : idx + len(word) + 12]
                hits.append(Hit(category, word, path, context))
    # 同一字段同一词只报一次
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict] = []
    for h in hits:
        key = (h.category, h.word, h.where)
        if key in seen:
            continue
        seen.add(key)
        unique.append(h.as_dict())
    return unique


def summarize(hits: list[dict]) -> dict:
    by_cat: dict[str, int] = {}
    for h in hits:
        by_cat[h["category"]] = by_cat.get(h["category"], 0) + 1
    return {"total": len(hits), "by_category": by_cat, "hits": hits}


def check_copy_pack(pack: dict, extra_words: list[str] | None = None) -> list[dict]:
    """发布文案也要查。标题和正文是限流的高发区。"""
    fake_content = {
        "story": {"text": " ".join(filter(None, [pack.get("title"), pack.get("body"),
                                                pack.get("closing")]))},
        "brand": {},
    }
    for tag in pack.get("tags") or []:
        fake_content["story"]["text"] += " " + tag
    return check(fake_content, extra_words)
