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
from .text import strip_corner_brackets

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

# "顶部压了字"的边缘密度阈值（0-255，算法见 prepare._top_edge）。
# 实测韩束的代言人候选：干净人像 5.5、海报 17.2、带平台角标的 25~52。
# 取 16 是让干净人像和"只有一点点水印"的都能留下，把真正的营销海报压下去。
TEXT_BAND_EDGE = 16.0

# 代言人槽要"高清、无字"：标题里的这些词能区分写真/壁纸和官宣海报。
# 只看边缘密度不够——紧凑人像的头发也会把 top_edge 顶到 17+。
CLEAN_WORDS = ("写真", "壁纸", "美图", "神图", "生图", "高清", "原图")
POSTER_WORDS = (
    "海报", "广告", "KV", "直播", "官宣", "宣传", "发布会", "品牌活动",
    "同款", "购买", "旗舰店", "二维码", "水印",
)


def _entry_text(entry: dict) -> str:
    """参与 want 命中的所有字段；搜索结果的来源标题在 from_site 里。"""
    return " ".join(
        str(entry.get(k) or "") for k in ("name", "alt", "text", "from_site", "page_title")
    ).lower()


def _source_text(entry: dict) -> str:
    """判断"官宣海报 vs 写真"只用来源标题/描述，不用搜索词 alt。

    搜索结果的 alt 是所有候选共用的查询词（例如“…写真…”），拿它判断
    "这张图像写真"会让每一张都拿到加分——这个坑在韩束封面候选上实际出现过。
    """
    return " ".join(
        str(entry.get(k) or "") for k in ("from_site", "page_title", "name", "text")
    ).lower()


def _prefer_clean_ok(entry: dict, slot: Slot, hints: dict) -> bool:
    """代言人槽的硬门槛：高清 + 无字 + 不要把人物裁掉太多。

    不满足就**不自动采纳**，宁可留空让人在候选里挑——用户明确说过不要
    "低清、带大字"的官宣海报。紧凑人像的 top_edge 可能偏高，所以标题里
    带写真/壁纸/高清等词时放宽边缘密度这一条。
    """
    w, h = entry.get("w") or 0, entry.get("h") or 0
    short_min = hints.get("min_short") or 0
    long_min = hints.get("min_long") or 0
    if w and h:
        if short_min and min(w, h) < short_min:
            return False
        if long_min and max(w, h) < long_min:
            return False
        if slot.ratio:
            img_ratio = w / h
            loss = 1 - min(img_ratio, slot.ratio) / max(img_ratio, slot.ratio)
            if loss > hints.get("max_crop_loss", 1.0):
                return False
    blob = _source_text(entry)
    if any(word in blob for word in POSTER_WORDS):
        return False
    edge = entry.get("top_edge")
    if edge is not None and edge > TEXT_BAND_EDGE:
        if not any(word in blob for word in CLEAN_WORDS):
            return False
    return True

# 产品图的最小边长。真实产品照至少这个尺寸——这条比关键词可靠，
# 页脚的社交图标往往连 naturalWidth 都是 0。
MIN_PRODUCT_PX = 200

# 每个槽位认哪些文字线索、优先哪个来源页
SLOT_HINTS: dict[str, dict] = {
    # strict = "这个槽的图必须是某样东西"：文字一条 want 都没命中的图不要，
    # 宁可留空去走图片搜索，也不要塞一张"比例刚好但根本不是"的图。
    # 只给这三个槽开——logo 槽必须真是 logo，代言人槽必须真是人。
    # story_hero / timeline_1 是"一张对得上品牌/那场活动的图"，大横幅本来就合格，
    # 开严格会把它们弄空。
    "cover_logo": {
        "want": ("logo", "标志", "品牌标识"),
        "pages": ("首页",),
        "penalty": ("slides/", "product/", "article/"),
        "strict": True,
        # 容器 class 里有 logo 也算命中。韩束官网的真 logo 在一个 <div class="logo">
        # 里，而那张图的 alt 是"韩束明星产品"——光看文字永远认不出来。
        "accept_flag": "logo",
    },
    "cover_hero_1": {
        "want": ("代言", "大使", "艺人", "形象", "合作", "全球品牌"),
        "pages": ("品牌故事", "首页"),
        "strict": True,
        "prefer_clean": True,     # 用户要"干净人像"：顶部压着标题/角标的海报降权
        # 封面人像在 2x 出图里约 532x918；短边 <900 / 长边 <1400 的图会发虚。
        "min_short": 900,
        "min_long": 1400,
        # 比例差太多会把人物裁掉一大块（正方形 -> 0.58 会裁掉 42% 的宽度）
        "max_crop_loss": 0.30,
    },
    "cover_hero_2": {
        "want": ("代言", "大使", "艺人", "形象", "合作"),
        "pages": ("品牌故事", "首页"),
        "strict": True,
        "prefer_clean": True,
        "min_short": 900,
        "min_long": 1400,
        "max_crop_loss": 0.30,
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


# 常见的**占位/导航**名字。它们出现在 alt 或文件名里，但永远不是产品名。
#
# 两类：一是图片占位符（韩束官网每张产品图的 alt 都是 "main"，真名在容器的第一行
# 文字里）；二是页脚的社交/导航入口——系列页上那些 1920x1081 的 alt="about" 横幅
# 能过尺寸和比例闸门，不挡就会变成"产品"。
JUNK_NAMES = frozenset({
    "main", "image", "img", "pic", "picture", "photo", "banner", "swiper", "slide",
    "icon", "logo", "bg", "thumb", "thumbnail", "default", "untitled", "blank",
    "about", "search", "wechat", "weibo", "weixin", "tianmao", "tmall", "taobao",
    "qrcode", "erweima", "video", "share", "menu", "nav",
    "图片", "图标", "主图", "产品图", "二维码", "微信", "微博", "分享",
})


def is_junk_name(name: str) -> bool:
    """这个名字是不是个占位符，而不是产品名。

    项目里原本没有针对"名字"的垃圾过滤——`is_junk` 只看图和 URL，于是
    `alt="main"` 一路走到成品的标题栏里。这里补上。
    """
    n = (name or "").strip().lower()
    if not n:
        return True
    if n in JUNK_NAMES:
        return True
    # 纯数字（文件名、序号），纯标点
    return n.isdigit() or not any(ch.isalnum() or "一" <= ch <= "鿿" for ch in n)


# 营销/状态词。官网的单品名常常把它们顶在最前面，产品位上只有两行，
# 该突出产品名而不是"新"字。
PROMO_WORDS = (
    "全新上市", "新品上市", "即将上市", "现已上市", "隆重上市", "重磅上市", "首发上市",
    "全新升级", "焕新升级", "新升级", "全新", "新品", "新款", "上新", "上市", "首发",
    "预售", "限量发售", "限量", "爆款", "热卖", "明星同款", "口碑推荐", "断货王",
)
_TAG_RE = re.compile(r"[【\[]\s*([^】\]]*?)\s*[】\]]")
_LEAD_SEP = " \t·•:：-—–|｜,，、。"


def display_name(name: str) -> str:
    """去掉单品名里的营销标签，只留产品名。

        【全新上市】「油皮双萃」娇韵诗双萃焕活修护精华-轻盈版
            → 油皮双萃娇韵诗双萃焕活修护精华-轻盈版
        全新第九代「黄金双萃」双萃焕活修护精华 → 第九代黄金双萃双萃焕活修护精华

    只删**状态词**：括号里要是产品昵称（【白月光精华】）就原样保留。
    "全新"出现在名字中间也删掉——它永远是个状态词，不是产品名的一部分。
    角括号「」本身也去掉（成品不用角括号，见 brandkit/text.py）。
    清完为空（整条都是营销词）就退回原名，不交出空标签。
    幂等：对已经干净的名字再跑一遍不会有变化。
    """
    raw = re.sub(r"\s+", " ", (name or "")).strip()
    if not raw:
        return raw

    def _tag(match: re.Match) -> str:
        inner = match.group(1).strip()
        return "" if any(w in inner for w in PROMO_WORDS) else match.group(0)

    text = _TAG_RE.sub(_tag, raw)
    # 删掉标签后留下的分隔符和空白（"】「" 之间不会留东西，但 "【x】 " 会留空格）
    text = re.sub(r"\s+", " ", text).strip(_LEAD_SEP)

    # 开头的状态词可能叠着来（"全新上市新品…"），反复剥到不是为止。
    # 长的先匹配，否则 "全新" 会先把 "全新上市" 切掉一半。
    changed = True
    while changed:
        changed = False
        for word in sorted(PROMO_WORDS, key=len, reverse=True):
            if text.startswith(word):
                text = text[len(word):].lstrip(_LEAD_SEP)
                changed = True
                break

    # 中间的状态词："…精华全新双萃…" 里的"全新"同样没有信息量
    text = text.replace("全新", "").strip(_LEAD_SEP)
    # 成品不用角括号（见 brandkit/text.py）：括号去掉、里面的字保留
    return strip_corner_brackets(text).strip(_LEAD_SEP) or strip_corner_brackets(raw)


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


def want_hit(slot: Slot, entry: dict) -> str | None:
    """这张图命中了槽位的哪个 want 关键词，没有就 None。

    打分和采纳两边共用这一个判据——两处各写一遍就会打架。
    """
    hints = SLOT_HINTS.get(slot.id, PRODUCT_HINTS)
    # 搜索结果的 alt 是查询词（可能本身就含"代言/写真"），拿它判命中等于没判。
    # 搜索侧只看真实来源标题；人名写真查询由调用方用 person_query 另行放行。
    text = _source_text(entry) if entry.get("search") else _entry_text(entry)
    hit = next((k for k in hints.get("want", ()) if k in text), None)
    if hit:
        return hit
    # 有些槽靠"容器标记"比靠文字可靠：韩束官网的真 logo 在一个 <div class="logo">
    # 里，而那张图的 alt 是"韩束明星产品"，名字里一个 logo 字样都没有。
    flag = hints.get("accept_flag")
    return f"{flag}标记" if flag and entry.get(flag) else None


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
    blob = _entry_text(entry)
    source = _source_text(entry)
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

    hit = want_hit(slot, entry)
    if hit:
        score += 1.5
        reasons.append(f"文字含「{hit}」")

    # 用户要"高清、无字"的代言人图：官宣海报降权，写真/壁纸标题加分。
    # 这里只影响排序；真正"不达标就不自动采纳"的硬门槛在 _prefer_clean_ok。
    if hints.get("prefer_clean"):
        edge = entry.get("top_edge")
        clean_title = any(word in source for word in CLEAN_WORDS)
        if edge is not None and edge > TEXT_BAND_EDGE:
            score -= 1.0 if clean_title else 2.5
            reasons.append(
                f"顶部边缘偏高（{edge:.0f}）" + ("，但标题像写真" if clean_title else "，像压字海报")
            )
        if clean_title:
            score += 0.8
            reasons.append("标题像写真/壁纸")
        if any(word in source for word in POSTER_WORDS):
            score -= 2.5
            reasons.append("标题像营销海报")
        short_min = hints.get("min_short")
        long_min = hints.get("min_long")
        if w and h:
            if short_min and min(w, h) < short_min:
                score -= 3.0
                reasons.append(f"短边 {min(w, h)}px 不够高清（<{short_min}）")
            if long_min and max(w, h) < long_min:
                score -= 3.0
                reasons.append(f"长边 {max(w, h)}px 不够高清（<{long_min}）")
        if _prefer_clean_ok(entry, slot, hints):
            # 干净人像的比例往往不如官宣海报贴槽位；给一个明确的"质量合格"加分，
            # 否则 5.0 的比例权重会让"比例刚好但全是字"的海报一直赢。
            score += 2.0
            reasons.append("满足高清/无字人像门槛")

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


def image_key(entry: dict) -> set[str]:
    """一张图的身份：源 URL（去掉 query）+ 本地文件名。

    两个都要，是因为 plan 里**手动选的图没有 src，只有 local**
    （见 app.py 的 api_set_slot）。只看 src 会漏掉手动选的那些，
    于是"已被占用"判不出来，同一个槽位的图又出现在别的槽位候选里。
    """
    keys: set[str] = set()
    src = str(entry.get("src") or "")
    if src:
        keys.add(src.split("?")[0])
    local = str(entry.get("local") or "")
    if local:
        keys.add(local.replace("\\", "/").rsplit("/", 1)[-1])
    return keys


def rank_candidates(
    slot: Slot, pool: list[dict], crawl: dict, limit: int = 8, exclude: set[str] | None = None
) -> list[dict]:
    """按适配度排序候选。exclude 里的图已被别的槽占用——同一张图不该占两个槽。"""
    exclude = exclude or set()
    scored = []
    for entry in pool:
        if not entry.get("local"):
            continue
        if image_key(entry) & exclude:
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
    # 名字是占位符的也否掉：系列页顶部的横幅常常 alt="about"，尺寸和比例都过得去，
    # 不挡住就会当成一个叫 about 的产品。
    name = (card.get("name") or "").strip() or (card.get("alt") or "").strip()
    if is_junk_name(name):
        return False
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
            # 用抓取器已经解析好的 name：它会把占位 alt 换成容器第一行的真名
            # （韩束官网每张产品图都是 alt="main"）。alt 只在 name 缺失时兜底——
            # 偏好逻辑只留一份，两处各写一遍就会打架。
            name = (card.get("name") or "").strip()
            if is_junk_name(name):
                alt = (card.get("alt") or "").strip()
                name = "" if is_junk_name(alt) else alt
            # 落到成品标签上的名字去掉营销词：【全新上市】「油皮双萃」… → 「油皮双萃」…
            name = display_name(name)
            items.append({"name": name, "src": src})
        if items:
            pages.append({"heading": series_name or "明星产品", "items": items})
    return pages


def build_product_pages(crawl: dict, max_pages: int = MAX_PAGES) -> dict:
    """按分页规则把产品切片，并报告被丢弃的。

    **分页在单个系列内部做**——一页就是一个系列，页标题才和页里的产品对得上。

    从前是把所有系列的产品**拍平**、再按 4 个一组重切，标题却按系列顺序取：
    只有"每个系列恰好 4 个产品"时才碰巧正确（谷雨正好是 3 系列 × 4），
    换成每系列七八个的韩束就整页错位——标题写"玻色因紫金系列"，
    里面全是美白抚纹的产品，图和名还都来自另一个系列页。
    """
    raw_pages = products_from_series(crawl, max_pages)
    live = [p for p in raw_pages if p["items"]]
    if not live:
        return {"pages": [], "dropped": [], "headings": []}

    pages: list[dict] = []
    dropped: list[dict] = []
    budget = max_pages
    remaining = len(live)
    for raw in live:
        items = raw["items"]
        if budget <= 0:
            dropped.extend(items)
            remaining -= 1
            continue
        # 系列多就一页一个（三个系列正好三页）；系列少（比如只有一个）
        # 就把省下来的页给它，别白白丢掉产品
        n_pages = max(1, min(budget, budget // remaining))
        sizes = distribute(len(items), n_pages)
        cursor = 0
        for size in sizes:
            pages.append({"heading": raw["heading"] or "明星产品",
                          "items": items[cursor : cursor + size]})
            cursor += size
        budget -= len(sizes)
        remaining -= 1
        dropped.extend(items[cursor:])

    return {
        "pages": pages,
        "dropped": dropped,
        "headings": [p["heading"] for p in raw_pages],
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
        hints = SLOT_HINTS.get(slot.id, PRODUCT_HINTS)
        # strict 槽（logo、代言人）：只在**文字命中 want** 的图里挑。
        # 一条都没命中就留空——留空会走图片搜索（SLOT_QUERIES 里有代言人那两条），
        # 而从前这类图靠比例就能拿 6.6 分被采纳（比例权重 5.0，文字命中只加 1.5），
        # 于是代言人位上摆的是一张产品图。
        if hints.get("strict"):
            ranked = [r for r in ranked if want_hit(slot, r)]
        candidates[slot.id] = ranked
        # 代言人槽：官网给的人像如果全是低清/带字海报，宁可留空走图片搜索，
        # 也不要自动塞一张"明显不高清、还有很多字"的官宣 KV。
        if hints.get("prefer_clean") and ranked:
            clean = [r for r in ranked if _prefer_clean_ok(r, slot, hints)]
            if not clean:
                unfilled.append(slot.id)
                review.append({
                    "slot": slot.id, "kind": "文字/清晰度", "severity": 80,
                    "detail": "候选里没有同时满足高清、无字的人像（带标题/角标或分辨率不够）",
                    "hint": "在候选里手动挑一张，或换「人名 + 写真 高清」重新搜。",
                })
                continue
            ranked = clean
        # 分数太低不如不填——宁可留占位让人工补，也不塞一张无关的图
        if not ranked or ranked[0]["score"] < 1.5:
            unfilled.append(slot.id)
            continue
        best = ranked[0]
        used |= image_key(best)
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
