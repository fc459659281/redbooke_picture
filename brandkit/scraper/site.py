"""官网抓取。

这是"模型不联网"的补偿层：事实的**来源 URL 只能由这里产出**，模型只负责
把抓到的正文组织成结构化事实，绝不允许它自己写 URL（它写的会是看起来很像
真链接的假链接，比没有链接更危险）。

用 Playwright 而不是 httpx，因为：
  * 品牌官网大量是 JS 渲染的，httpx 拿到的是空壳
  * 百度百科对 httpx 返 403，Playwright 能过
  * 懒加载图片要靠滚动才会出现在 DOM 里
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.sync_api import Browser, Page, sync_playwright

from ..config import Config

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".svg", ".avif")

_EXTRACT_JS = """() => {
    const abs = (u) => { try { return new URL(u, location.href).href; } catch (e) { return u; } };

    const images = [];
    document.querySelectorAll('img').forEach(img => {
        const src = img.currentSrc || img.src;
        if (!src) return;
        const r = img.getBoundingClientRect();
        // logo 天生就小，会被 min_px 闸门整个滤掉（韩束官网的 logo 只有 240px 宽），
        // 而 logo 槽没有别的来源，所以单独标出来让服务端放过它。
        // 判据用**容器 class/id**，比 alt 可靠：韩束那个 logo 的 alt 是"韩束明星产品"，
        // 名字里一个 logo 字样都没有。
        const logoish = !!(img.closest('[class*="logo" i], [id*="logo" i]')
                           || /logo/i.test(String(img.className || ''))
                           || /logo/i.test(src));
        images.push({
            src: abs(src),
            alt: (img.alt || '').trim(),
            w: img.naturalWidth || 0,
            h: img.naturalHeight || 0,
            css_w: Math.round(r.width), css_h: Math.round(r.height),
            cls: String(img.className || '').slice(0, 60),
            logo: logoish,
        });
    });
    // 背景图也算：品牌官网的主视觉常用 background-image
    document.querySelectorAll('*').forEach(el => {
        const bg = getComputedStyle(el).backgroundImage;
        if (bg && bg !== 'none' && bg.includes('url(')) {
            const m = bg.match(/url\\(["']?([^"')]+)["']?\\)/);
            if (m) {
                const r = el.getBoundingClientRect();
                images.push({
                    src: abs(m[1]), alt: '', w: 0, h: 0,
                    css_w: Math.round(r.width), css_h: Math.round(r.height),
                    cls: 'bg:' + String(el.className || '').slice(0, 50),
                });
            }
        }
    });

    const links = [];
    document.querySelectorAll('a[href]').forEach(a => {
        const text = (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim();
        links.push({ href: abs(a.getAttribute('href')), text: text.slice(0, 40) });
    });

    // 卡片：以**图**为中心往上找一个含可读文字的祖先。
    //
    // 不用"含且仅含一张图的 li"那种写法——产品列表里同一张图常在遮罩层里重复一次
    // （谷雨官网就是 div.img 和 div.mask 各一份），恰好一张图的规则会全部漏掉。
    // 以图为中心、按 src 去重，就不受这种重复影响。
    //
    // 名字优先取 alt，但**占位 alt 不算**：韩束官网每张产品图的 alt 都是 "main"，
    // 真名在容器的第一行（"377淡斑精华液"，第二行是卖点）。旧写法 alt || text
    // 会让所有产品都叫 main。整块文字合起来当名字也不行——会超产品名的字数预算。
    const ALT_JUNK = /^(main|image|img|pic|picture|photo|banner|swiper|slide|icon|logo|bg|thumb|default|图片|图标|主图|产品图)$/i;
    const cards = [];
    document.querySelectorAll('img').forEach(img => {
        const src = img.currentSrc || img.src;
        if (!src) return;
        let el = img.parentElement, depth = 0, text = '', first = '';
        while (el && depth < 6) {
            const raw = (el.innerText || '').trim();
            const t = raw.replace(/\\s+/g, ' ').trim();
            if (t.length >= 2 && t.length <= 90) {
                text = t;
                first = (raw.split('\\n').map(s => s.trim()).filter(Boolean)[0] || t).slice(0, 60);
                break;
            }
            el = el.parentElement; depth++;
        }
        const alt = (img.alt || '').trim();
        const name = ALT_JUNK.test(alt) ? (first || alt) : (alt || first);
        if (!name) return;
        const a = img.closest('a');
        cards.push({
            name, alt, text,
            src: abs(src),
            href: a ? abs(a.getAttribute('href')) : '',
            w: img.naturalWidth || 0, h: img.naturalHeight || 0,
        });
    });

    const main = document.querySelector('main') || document.body;
    return {
        title: document.title,
        text: (main.innerText || '').replace(/\\n{3,}/g, '\\n\\n').slice(0, 20000),
        images, links, cards,
    };
}"""


@dataclass
class PageData:
    url: str
    title: str = ""
    text: str = ""
    images: list[dict] = field(default_factory=list)
    links: list[dict] = field(default_factory=list)
    cards: list[dict] = field(default_factory=list)
    ok: bool = True
    error: str = ""

    def to_json(self) -> dict:
        return {
            "url": self.url, "title": self.title, "ok": self.ok, "error": self.error,
            "text_len": len(self.text),
            "images": len(self.images), "links": len(self.links), "cards": len(self.cards),
        }


def _same_site(a: str, b: str) -> bool:
    try:
        ha, hb = urlparse(a).hostname or "", urlparse(b).hostname or ""
    except ValueError:
        return False
    ha = ha.removeprefix("www.")
    hb = hb.removeprefix("www.")
    return ha == hb or ha.endswith("." + hb) or hb.endswith("." + ha)


class SiteCrawler:
    """抓一个站点的若干页面。复用同一个浏览器实例。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.min_px = int(cfg.scrape.min_image_px)
        self.scroll_steps = int(cfg.scrape.scroll_steps)
        self.scroll_pause = int(cfg.scrape.scroll_pause_ms)
        self.timeout = int(cfg.scrape.page_timeout_ms)
        self._pw = None
        self._browser: Browser | None = None
        self.visited: dict[str, PageData] = {}

    def __enter__(self) -> "SiteCrawler":
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-features=IsolateOrigins,site-per-process"],
        )
        return self

    def __exit__(self, *exc: object) -> None:
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()

    def visit(self, url: str, *, scroll: bool = True) -> PageData:
        """打开一个页面，取回正文、图片、链接。失败不抛异常，返回 ok=False。"""
        if url in self.visited:
            return self.visited[url]

        page: Page = self._browser.new_context(
            viewport={"width": 1440, "height": 900}, user_agent=UA
        ).new_page()
        data = PageData(url=url)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout)
            page.wait_for_timeout(1200)
            if scroll:
                for _ in range(self.scroll_steps):
                    page.mouse.wheel(0, 2000)
                    page.wait_for_timeout(self.scroll_pause)
                page.evaluate("window.scrollTo(0, 0)")
                page.wait_for_timeout(400)
            raw = page.evaluate(_EXTRACT_JS)
            data.title = raw.get("title") or ""
            data.text = raw.get("text") or ""
            data.links = _clean_links(raw.get("links") or [], url)
            data.images = _clean_images(raw.get("images") or [], self.min_px, url)
            data.cards = _clean_cards(raw.get("cards") or [], url, self.min_px)
        except Exception as exc:
            data.ok = False
            data.error = f"{type(exc).__name__}: {str(exc)[:200]}"
        finally:
            page.context.close()

        self.visited[url] = data
        return data


def _clean_images(images: list[dict], min_px: int, base: str) -> list[dict]:
    """去重、过滤掉图标级小图、补全相对地址。"""
    seen: set[str] = set()
    out: list[dict] = []
    for img in images:
        src = (img.get("src") or "").strip()
        if not src or src.startswith("data:"):
            continue
        src = urljoin(base, src)
        key = src.split("?")[0]
        if key in seen:
            continue
        # 尺寸判断：有 natural 尺寸就按它，没有（背景图）就按 CSS 尺寸。
        # **带 logo 标记的图不受这条限制**——logo 就这么大，300px 的闸门会把官网
        # logo 整个滤掉，而 logo 槽没有别的来源（韩束官网的真 logo 只有 240px 宽）。
        w = img.get("w") or img.get("css_w") or 0
        h = img.get("h") or img.get("css_h") or 0
        if not img.get("logo") and max(w, h) and max(w, h) < min_px:
            continue
        if not src.lower().split("?")[0].endswith(IMAGE_EXT) and "?" not in src:
            continue
        seen.add(key)
        out.append({"src": src, "alt": img.get("alt", ""), "w": w, "h": h,
                    "css": f"{img.get('css_w', 0)}x{img.get('css_h', 0)}",
                    "cls": img.get("cls", ""), "page": base,
                    "logo": bool(img.get("logo"))})
    return out


def _clean_cards(cards: list[dict], base: str, min_px: int) -> list[dict]:
    """清理卡片：去重、补全地址、丢掉明显不是产品的项（导航、页脚）。"""
    seen: set[str] = set()
    out: list[dict] = []
    for c in cards:
        src = (c.get("src") or "").strip()
        name = re.sub(r"\s+", " ", (c.get("name") or "")).strip()
        if not src or not name or src.startswith("data:"):
            continue
        src = urljoin(base, src)
        key = src.split("?")[0]
        if key in seen:
            continue
        if max(c.get("w") or 0, c.get("h") or 0) and max(c.get("w") or 0, c.get("h") or 0) < min_px:
            continue
        seen.add(key)
        out.append({
            "name": name, "alt": (c.get("alt") or "").strip(),
            "text": (c.get("text") or "").strip()[:90],
            "src": src, "href": c.get("href") or "",
            "w": c.get("w") or 0, "h": c.get("h") or 0,
            "page": base,
        })
    return out


def _clean_links(links: list[dict], base: str) -> list[dict]:
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for a in links:
        href = (a.get("href") or "").strip()
        text = re.sub(r"\s+", " ", (a.get("text") or "")).strip()
        if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        if not text:
            continue
        key = (href, text)
        if key in seen:
            continue
        seen.add(key)
        out.append({"href": href, "text": text, "same_site": _same_site(href, base)})
    return out


def classify_nav(links: list[dict], keywords: dict) -> dict[str, str]:
    """按关键词把导航链接归到语义角色。

    Phase 1 的规则版：中文官网的导航文字很直白（"品牌故事"/"品牌历程"/"产品中心"），
    关键词匹配的命中率已经很高。Phase 2 会用模型兜住规则没覆盖的写法。
    """
    result: dict[str, str] = {}
    # 按角色的关键词优先级排序，避免"产品"抢走"品牌故事"
    for role, words in keywords.items():
        for word in words:
            for link in links:
                if not link.get("same_site"):
                    continue
                if word.lower() in link["text"].lower():
                    result.setdefault(role, link["href"])
                    break
            if role in result:
                break
    return result


# 导航里既没有"品牌故事"也没有"品牌历程"时，用来找"关于/历史"页的形状。
#
# 娇韵诗中国官网就是这样：入口叫"信任Clarins的十大原因"，URL 是
# article-jiazhiyulishi-284.html（价值与历史）——导航关键词一个都命中不了。
# 结果发展历程页只能拿首页正文凑，"源自法国/服务与体验"配一排"—"当年份。
# 那一页其实写着 1954 年创立、1985/2002/2024 三代双精华。
HISTORY_URL_TOKENS = (
    "about", "story", "history", "lishi", "jiazhi", "guanyu", "qiyuan",
    "chuangshi", "jianshi", "pinpaigushi", "brand-story",
)
HISTORY_TEXT_TOKENS = ("故事", "历史", "历程", "关于", "认识", "传承", "大事记", "时光")


def find_history_pages(links: list[dict], limit: int = 2) -> list[dict]:
    """在首页链接里找"关于品牌/历史"的页面。

    只看**同站链接**；URL 里的拼音/英文（jiazhiyulishi、about、story）或链接文字
    （故事/历史/关于）命中即可——宁可多抓两页当素材，也不要让时间轴没有年份。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for link in links:
        if not link.get("same_site"):
            continue
        href = (link.get("href") or "").strip()
        text = (link.get("text") or "").strip()
        if not href or href in seen:
            continue
        low = href.lower()
        if any(tok in low for tok in HISTORY_URL_TOKENS) or any(t in text for t in HISTORY_TEXT_TOKENS):
            seen.add(href)
            out.append(link)
        if len(out) >= limit:
            break
    return out


def _url_shape(url: str) -> str:
    """URL 的形状：主机 + path，数字段通配，query/fragment 丢掉。

    谷雨的系列页是 product/1.html、product/2.html——同形，只差数字段。
    韩束的是 /list_14/?md=14、/list_15/?md=15——**只差在 query 上**，而旧写法把
    pattern 锚定在完整 URL 上（`^https://kans\\.cn/list_\\d+$`），一个都匹配不上，
    三个系列页全丢。带上主机是为了别把别站的 /product/2.html 也认成自家系列。
    """
    parsed = urlparse(url)
    return f"{parsed.netloc}{re.sub(r'[0-9]+', 'N', parsed.path or '/')}"


def find_series_pages(series_url: str, links: list[dict], limit: int = 3) -> list[dict]:
    """从产品总览页里找出系列子页。

    谷雨的产品总览在 product/1.html，各系列是 product/2.html、product/3.html、product/9.html。
    这样拿到的每个系列页正好对应卡片的一页产品，系列名还能直接当页标题用。

    两层判据，按顺序：
      1. **同形**——与总览页的 URL 形状一致（数字段通配、忽略 query）
      2. **兜底**——同站链接里文字含"系列"的，仅在第一层一无所获时启用

    第二层是必要的：很多官网不写"产品中心"，直接把系列名挂在一级导航里
    （韩束：377美白系列、X肽系列），而"产品系列"很可能被认成 /skin-care 这类品类页，
    那种情况下形状匹配必然为空。误收（比如"品牌系列故事"）会进待复核清单，
    不会静默进成品。

    返回 [{url, name}]，name 取链接文字（就是系列名）。
    """
    out: list[dict] = []
    seen: set[str] = set()

    def collect(link: dict) -> bool:
        """收下一个链接，返回是否已经凑够 limit。"""
        href = link.get("href") or ""
        if not href or href == series_url or href in seen:
            return False
        seen.add(href)
        out.append({"url": href, "name": (link.get("text") or "").strip()})
        return len(out) >= limit

    shape = _url_shape(series_url)
    for link in links:
        if _url_shape(link.get("href") or "") == shape and collect(link):
            return out

    if not out:
        for link in links:
            text = link.get("text") or ""
            if link.get("same_site") and "系列" in text and collect(link):
                break

    return out


def crawl_site(cfg: Config, site_url: str, *, max_pages: int = 6, nav_fallback=None) -> dict:
    """抓首页 + 语义页。返回 {home, pages, semantic, images}。

    nav_fallback(links, missing_roles) -> {角色: href} 是**可选**的模型兜底，
    只在关键词规则有栏目没认出来时才调用（省一次调用）。这里不自己建模型客户端——
    由调用方传进来，抓取层因此保持与 AI 无关，`--skip-ai` 下传 None 即可。
    """
    keyword_map = {k: list(v) for k, v in (cfg.scrape.nav_keywords or {}).items()}
    result: dict = {"home": None, "pages": {}, "semantic": {}, "series": [],
                    "images": [], "cards": [], "errors": []}

    with SiteCrawler(cfg) as crawler:
        home = crawler.visit(site_url)
        result["home"] = home
        if not home.ok:
            result["errors"].append({"url": site_url, "error": home.error})
            return result

        semantic = classify_nav(home.links, keyword_map)

        missing = [r for r in keyword_map if r not in semantic]
        if missing and nav_fallback is not None:
            guessed = nav_fallback(home.links, missing) or {}
            # 只收我们点名要的栏目：模型多给的键会让没认出来的栏目凭空长出来
            semantic.update({k: v for k, v in guessed.items() if k in missing and v})

        result["semantic"] = semantic

        for role, url in list(semantic.items())[:max_pages]:
            page = crawler.visit(url)
            result["pages"][role] = page
            if not page.ok:
                result["errors"].append({"url": url, "error": page.error})

        # 品牌故事/品牌历程一个都没认出来时，按 URL/链接文字的形状补抓"关于/历史"页。
        # 时间轴的主语是年份；没有历史页，模型只能拿首页正文凑，年份写"—"。
        if "品牌故事" not in semantic and "品牌历程" not in semantic:
            for i, link in enumerate(find_history_pages(home.links, limit=2)):
                role = ("品牌故事", "品牌历程")[i]
                page = crawler.visit(link["href"])
                result["pages"][role] = page
                result["semantic"][role] = link["href"]
                if not page.ok:
                    result["errors"].append({"url": link["href"], "error": page.error})

        # 产品系列子页：产品总览页 + 各系列页，正好对应卡片的 1-3 页产品，
        # 而且系列名可以直接当页标题用（比"明星产品展示 (一)"有信息量）。
        result["series"] = []
        series_url = semantic.get("产品系列")
        if series_url:
            overview = result["pages"].get("产品系列")
            links = list(overview.links if overview else []) + list(home.links)
            for item in find_series_pages(series_url, links, limit=3):
                page = crawler.visit(item["url"])
                result["series"].append(
                    {"url": item["url"], "name": item["name"] or page.title, "page": page}
                )
                if not page.ok:
                    result["errors"].append({"url": item["url"], "error": page.error})

        all_pages = [home, *result["pages"].values(),
                     *[s["page"] for s in result["series"]]]

        # 图片汇总：全部页面，带来源页与 alt，供后续分配槽位
        seen: set[str] = set()
        pool: list[dict] = []
        for page in all_pages:
            for img in page.images:
                key = img["src"].split("?")[0]
                if key in seen:
                    continue
                seen.add(key)
                pool.append({**img, "from": page.url, "page_title": page.title})
        result["images"] = pool

        # 卡片汇总：这些是"名字 + 图"的成对关系，产品槽配对的首选依据
        seen_cards: set[str] = set()
        cards: list[dict] = []
        for page in all_pages:
            for card in page.cards:
                key = card["src"].split("?")[0]
                if key in seen_cards:
                    continue
                seen_cards.add(key)
                cards.append({**card, "from": page.url, "page_title": page.title})
        result["cards"] = cards

    return result


def page_text_bundle(crawl: dict, limit_per_page: int = 6000) -> list[dict]:
    """把抓到的正文整理成"带真实 URL 的文本块"，喂给模型抽取事实。

    只给 URL 和正文——模型的任务是从中摘事实，不是去找来源。
    """
    bundle: list[dict] = []
    home = crawl.get("home")
    if home and home.ok:
        bundle.append({"url": home.url, "title": home.title,
                       "role": "首页", "text": home.text[:limit_per_page]})
    for role, page in (crawl.get("pages") or {}).items():
        if page.ok:
            bundle.append({"url": page.url, "title": page.title,
                           "role": role, "text": page.text[:limit_per_page]})
    return bundle


def save_crawl(run_dir: str | Path, crawl: dict) -> Path:
    """把抓取结果落盘。图片 URL 与正文都要留档，便于核查与局部重跑。"""
    import json

    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    out = run_dir / "crawl.json"
    slim = {
        "home": crawl["home"].to_json() if crawl.get("home") else None,
        "pages": {r: p.to_json() for r, p in (crawl.get("pages") or {}).items()},
        "series": [
            {"url": s["url"], "name": s["name"], "page": s["page"].to_json(),
             "cards": s["page"].cards}
            for s in (crawl.get("series") or [])
        ],
        "semantic": crawl.get("semantic"),
        "images": crawl.get("images") or [],
        "cards": crawl.get("cards") or [],
        "errors": crawl.get("errors") or [],
        "texts": page_text_bundle(crawl),
    }
    out.write_text(json.dumps(slim, ensure_ascii=False, indent=2), encoding="utf-8")
    return out
