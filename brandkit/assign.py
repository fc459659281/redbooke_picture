"""把抓到的图片分配到 17 个槽位。

原则：**能用官网自带的结构就不用猜**。
  * 产品槽：官网产品系列页的卡片本身就是"产品名 + 产品图"的成对关系，直接取用
  * 封面 logo、形象大片、活动图：靠 alt/文字/来源页/比例打分排序
  * 打不出分的（多半是代言人那两张）：交给图片搜索 + 人工，不硬凑

AI 只在两处介入：整页导航无法用规则归类时，以及产品图↔产品名需要看图确认时。
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from .config import Config
from .layout import MAX_PAGES, distribute
from .slots import Slot, build_slots

# 这些不是可用的品牌素材（二维码、社交入口、招聘、图标）
#
# 分成中文词和 ASCII 词两类，因为匹配方式必须不同：
#   * 中文用子串匹配就够了
#   * ASCII 词**不能用子串**。曾经把 "app" 当子串匹配，结果百度图片的 URL 里
#     全都带 `&app=138` 这个查询参数，于是所有搜索候选都被判成"疑似二维码"、
#     集体扣 3 分，整个图片搜索功能等于失效，而且报错信息还看不出原因。
#     ASCII 词只在 URL 的**路径段**里匹配，文本里按词边界匹配。
CJK_JUNK = (
    "二维码", "微信", "微博", "公众号", "小程序", "抖音", "快手", "小红书",
    "招聘", "联系", "客服", "扫一扫", "关注我们",
)
ASCII_JUNK = (
    "qrcode", "erweima", "favicon", "icon", "sprite", "placeholder",
    "loading", "arrow", "btn", "share", "logo2",
)
_PATH_JUNK_RE = re.compile(
    r"(?:^|[/_.\-])(" + "|".join(ASCII_JUNK) + r")(?:[/_.\-]|$)", re.I
)
_WORD_JUNK_RE = re.compile(
    r"(?<![a-z0-9])(" + "|".join(ASCII_JUNK) + r")(?![a-z0-9])", re.I
)

# 横幅图的比例下限：产品图是竖版或近方，宽高比超过这个值的一律不是产品
BANNER_RATIO = 2.0

# 产品图的最小边长。真实产品照至少这个尺寸——这条比关键词可靠，
# 页脚的社交图标往往连 naturalWidth 都是 0。
MIN_PRODUCT_PX = 200

# 每个槽位认哪些文字线索、优先哪个来源页
SLOT_HINTS: dict[str, dict] = {
    "cover_logo": {
        "want": ("logo", "标志", "品牌标识"),
        "pages": ("首页",),
        "penalty": ("slides/", "product/", "article/"),
    },
    "cover_hero_1": {
        "want": ("代言", "大使", "艺人", "形象", "合作", "全球品牌"),
        "pages": ("品牌故事", "首页"),
    },
    "cover_hero_2": {
        "want": ("代言", "大使", "艺人", "形象", "合作"),
        "pages": ("品牌故事", "首页"),
    },
    "story_hero": {
        "want": ("品牌", "形象", "故事", "科研", "研发", "实验室", "中国科技"),
        "pages": ("品牌故事", "首页"),
        "prefer_large": True,
    },
    "timeline_1": {
        "want": ("活动", "发布", "签约", "现场", "获奖", "荣誉", "峰会", "仪式"),
        "pages": ("品牌历程", "品牌荣誉", "品牌故事"),
    },
}
PRODUCT_HINTS = {"want": (), "pages": ("产品系列",)}


def is_junk(entry: dict) -> bool:
    """这张图是不是"根本不是素材"（二维码、页脚社交入口、图标）。

    中文按子串、ASCII 按路径段/词边界——原因见 CJK_JUNK 上面的注释。
    """
    from urllib.parse import urlparse

    text = " ".join(
        str(entry.get(k) or "") for k in ("name", "alt", "text", "cls")
    ).lower()
    if any(j in text for j in CJK_JUNK):
        return True
    if _WORD_JUNK_RE.search(text):
        return True

    src = str(entry.get("src") or "")
    path = urlparse(src).path if src else ""
    if path and _PATH_JUNK_RE.search(path):
        return True
    return False


def ratio_score(img_ratio: float, target: float) -> float:
    """比例越接近越高。用对数差，避免"太宽"和"太高"被不对称对待。"""
    if img_ratio <= 0 or target <= 0:
        return 0.0
    return math.exp(-2.0 * abs(math.log(img_ratio / target)))


def crop_loss(img_ratio: float, target: float) -> float:
    """按槽位比例预裁后，图像面积会损失多少（0-1）。

    cover 裁剪时可见面积比例 = min/max，所以损失 = 1 - min/max。
    拿它排序比"比例差多少"直观：用户关心的是"这张图会被切掉多少"。
    """
    if img_ratio <= 0 or target <= 0:
        return 0.0
    return 1.0 - min(img_ratio, target) / max(img_ratio, target)


def _img_ratio(entry: dict) -> float:
    w, h = entry.get("w") or 0, entry.get("h") or 0
    if w and h:
        return w / h
    css = entry.get("css") or "0x0"
    try:
        cw, ch = (int(x) for x in css.split("x"))
    except ValueError:
        return 0.0
    return cw / ch if ch else 0.0


def _page_role(entry: dict, crawl: dict) -> str:
    """这张图来自哪个语义页。"""
    from_url = entry.get("from") or entry.get("page") or ""
    for role, page in (crawl.get("pages") or {}).items():
        if page.url == from_url:
            return role
    for series in crawl.get("series") or []:
        if series["url"] == from_url:
            return "产品系列"
    home = crawl.get("home")
    if home and home.url == from_url:
        return "首页"
    return ""


def score_for_slot(slot: Slot, entry: dict, crawl: dict) -> tuple[float, list[str]]:
    """给一张图对某个槽位的适配度打分。返回 (分数, 打分理由)。

    权重是调过的，不是拍的：
      * **比例占大头（5.0）**。裁掉三成的图，看起来就是"选错了"，
        而文字线索像不像只是"相关性"，差一点无所谓。
        早先比例权重只有 2.0，结果一个 750px 宽、要裁 33% 的图
        压过了一个 387px、只裁 6% 的图——因为前者靠"是大图+文字像"补回来了。
      * **分辨率只做档位，不做梯度**。要满足 2 倍图，530x490 的槽需要 1060x980 的源，
        多数品牌官网给不出；既然普遍达不到，梯度加分只会奖励"大而无当"的横幅。
      * 文字线索与来源页降为并列参考（1.5 / 1.0）。
    """
    hints = SLOT_HINTS.get(slot.id, PRODUCT_HINTS)
    reasons: list[str] = []
    score = 0.0
    blob = " ".join(str(entry.get(k) or "") for k in ("name", "alt", "text")).lower()
    src = (entry.get("src") or "").lower()
    w, h = entry.get("w") or 0, entry.get("h") or 0
    r = w / h if h else 0.0

    if not slot.crop:
        # logo 槽：contain 显示，图的比例无所谓（容器 520x120 跟 logo 的 1.85 无关），
        # 所以这里不能拿容器比例去比，判据只能是"它是不是一个 logo"。
        if "logo" in blob or "标志" in blob:
            score += 3.0
            reasons.append("文字含 logo/标志")
        if "logo" in src:
            score += 3.0
            reasons.append("路径含 logo")
        if r and 0.8 <= r <= 8:
            score += 1.0
            reasons.append(f"横版 r={r:.2f}")
        if 80 <= w <= 1000:
            score += 1.0
            reasons.append(f"宽度 {w} 适中")
        if r > 8:
            score -= 1.5
            reasons.append("过宽，不像 logo")
        if is_junk(entry):
            score -= 3.0
            reasons.append("疑似二维码/图标")
        return score, reasons

    rs = ratio_score(r, slot.ratio) if r else 0.0
    loss = crop_loss(r, slot.ratio) if r else 0.0
    score += 5.0 * rs
    reasons.append(f"比例{r:.2f}/目标{slot.ratio:.2f} 裁{loss * 100:.0f}%")
    if loss > 0.45:
        score -= 2.0
        reasons.append("裁掉近一半，多半是横幅换错了槽")

    # 分辨率：按"够不够 2 倍图"分档，不做梯度
    need = slot.target_px[0] * 2 if slot.target_px[0] else 0
    if need and w and h:
        if min(w, h) >= need * 0.9:
            score += 1.0
            reasons.append("分辨率够 2 倍图")
        elif min(w, h) >= need * 0.5:
            score += 0.3
            reasons.append("分辨率偏小")
        else:
            reasons.append(f"分辨率不足（{min(w, h)}px < 目标 {need}px）")

    hit = next((k for k in hints.get("want", ()) if k in blob), None)
    if hit:
        score += 1.5
        reasons.append(f"文字含「{hit}」")

    role = _page_role(entry, crawl)
    if role and role in hints.get("pages", ()):
        score += 1.0
        reasons.append(f"来自{role}页")

    for bad in hints.get("penalty", ()):
        if bad in src:
            score -= 1.5
            reasons.append(f"不像该槽素材({bad})")

    if is_junk(entry):
        score -= 3.0
        reasons.append("疑似二维码/图标/招聘")

    return score, reasons


def rank_candidates(
    slot: Slot, pool: list[dict], crawl: dict, limit: int = 8, exclude: set[str] | None = None
) -> list[dict]:
    """按适配度排序候选。exclude 里的 src 已被别的槽占用——同一张图不该占两个槽。"""
    exclude = exclude or set()
    scored = []
    for entry in pool:
        if not entry.get("local"):
            continue
        if (entry.get("src") or "").split("?")[0] in exclude:
            continue
        s, reasons = score_for_slot(slot, entry, crawl)
        scored.append({**entry, "score": round(s, 3), "reasons": reasons})
    scored.sort(key=lambda x: -x["score"])
    return scored[:limit]


def is_product_card(card: dict, series_name: str = "") -> bool:
    """这张卡片像不像"一个产品"。

    三道筛：
      1. 关键词——页脚的社交入口（官方微博之类）不是产品
      2. 真实尺寸——没有 naturalWidth 的多半是图标或未加载的图
      3. 比例——系列页顶部那张 1920x693 的横幅是宽图，产品图是竖版
    另外排掉名字与系列名相同的横幅卡片。
    """
    if is_junk(card):
        return False
    w, h = card.get("w") or 0, card.get("h") or 0
    if min(w, h) < MIN_PRODUCT_PX:
        return False
    if w / h > BANNER_RATIO:
        return False
    name = (card.get("name") or "").strip()
    if series_name and (name == series_name or series_name in name or name in series_name):
        return False
    return True


def products_from_series(crawl: dict, max_pages: int = MAX_PAGES) -> list[dict]:
    """从官网产品系列页取产品：系列页 -> 卡片页 -> 产品页标题就是系列名。

    比"抓全站图池再让 AI 猜哪个图是哪个产品"可靠得多——配对关系是官网自己给的。
    """
    series = (crawl.get("series") or [])[:max_pages]
    pages: list[dict] = []
    for s in series:
        series_name = (s.get("name") or "").strip()
        items: list[dict] = []
        seen: set[str] = set()
        for card in s["page"].cards or []:
            if not is_product_card(card, series_name):
                continue
            src = card.get("src") or ""
            if not src or src in seen:
                continue
            seen.add(src)
            # 优先用 alt：多数官网的 alt 就是干净的产品名
            name = (card.get("alt") or "").strip() or (card.get("name") or "").strip()
            items.append({"name": name, "src": src})
        if items:
            pages.append({"heading": series_name or "明星产品", "items": items})
    return pages


def build_product_pages(crawl: dict, max_pages: int = MAX_PAGES) -> dict:
    """按分页规则把产品切片，并报告被丢弃的。"""
    from .layout import dropped_items, split_items

    raw_pages = products_from_series(crawl, max_pages)
    flat = [item for p in raw_pages for item in p["items"]]
    if not flat:
        return {"pages": [], "dropped": [], "headings": []}

    sizes = distribute(len(flat), max_pages)
    pages: list[dict] = []
    cursor = 0
    headings = [p["heading"] for p in raw_pages]
    for i, size in enumerate(sizes):
        chunk = flat[cursor : cursor + size]
        cursor += size
        heading = headings[i] if i < len(headings) else ""
        if len(sizes) > len(headings) and i >= len(headings):
            heading = headings[-1] if headings else ""
        pages.append({"heading": heading or "明星产品", "items": chunk})

    return {
        "pages": pages,
        "dropped": dropped_items(flat, max_pages),
        "headings": headings,
    }


def auto_assign(
    cfg: Config,
    crawl: dict,
    pool: list[dict],
    product_pages: int = 3,
) -> dict:
    """给出每个槽位的首选图与候选列表。

    返回 {"assign": {slot: entry}, "candidates": {slot: [...]},
          "unfilled": [...], "image_review": [...]}

    image_review：首选图按槽位比例预裁后会损失超过 20% 面积的槽，按损失从大到小排。
    这些槽不是不能用，而是"官网没有更合适的素材"——值得你决定是接受裁切，
    还是走图片搜索/人工换一张。
    """
    slots = build_slots(product_pages)
    assign: dict[str, dict] = {}
    candidates: dict[str, list] = {}
    unfilled: list[str] = []
    review: list[dict] = []
    used: set[str] = set()

    for slot in slots:
        if slot.id.startswith("product_"):
            continue  # 产品槽由 build_product_pages 的配对结果直接给
        ranked = rank_candidates(slot, pool, crawl, exclude=used)
        candidates[slot.id] = ranked
        # 分数太低不如不填——宁可留占位让人工补，也不塞一张无关的图
        if not ranked or ranked[0]["score"] < 1.5:
            unfilled.append(slot.id)
            continue
        best = ranked[0]
        used.add((best.get("src") or "").split("?")[0])
        assign[slot.id] = best

        if slot.crop and _img_ratio(best):
            r = _img_ratio(best)
            loss = crop_loss(r, slot.ratio)
            # 预裁之后的实际像素，才是会被放大与否的依据
            rw = best.get("w") or 0
            cropped_px = min(rw, round((best.get("h") or 0) * r)) if r else 0
            need = (slot.target_px[0] or 0) * 2
            upscale = round(need / cropped_px, 1) if cropped_px and need else 0

            if loss > 0.20:
                review.append({
                    "slot": slot.id, "kind": "裁切",
                    "severity": round(loss * 100),
                    "detail": f"按槽位比例要裁掉 {loss * 100:.0f}%（{best.get('w')}x{best.get('h')}）",
                    "hint": "官网素材比例与槽位差得多。想更好就走图片搜索或人工换一张。",
                })
            elif upscale > 1.5:
                review.append({
                    "slot": slot.id, "kind": "分辨率",
                    "severity": round((upscale - 1) * 100),
                    "detail": f"预裁后只有 {cropped_px}px，要放大 {upscale} 倍才够 2 倍图，会发虚",
                    "hint": "官网没有更大的同比例素材。找一张更清晰的，或接受轻微发虚。",
                })

    review.sort(key=lambda x: -x["severity"])

    return {
        "assign": assign,
        "candidates": candidates,
        "unfilled": unfilled,
        "image_review": review,
    }
