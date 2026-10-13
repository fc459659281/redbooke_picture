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
        images.push({
            src: abs(src),
            alt: (img.alt || '').trim(),
            w: img.naturalWidth || 0,
            h: img.naturalHeight || 0,
            css_w: Math.round(r.width), css_h: Math.round(r.height),
            cls: String(img.className || '').slice(0, 60),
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
    // 名字优先取 alt（多数官网的 alt 就是干净的产品名），其次用邻近文字。
    const cards = [];
    document.querySelectorAll('img').forEach(img => {
        const src = img.currentSrc || img.src;
        if (!src) return;
        let el = img.parentElement, depth = 0, text = '';
        while (el && depth < 6) {
            const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
            if (t.length >= 2 && t.length <= 90) { text = t; break; }
            el = el.parentElement; depth++;
        }
        const alt = (img.alt || '').trim();
        const name = alt || text;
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
        # 尺寸判断：有 natural 尺寸就按它，没有（背景图）就按 CSS 尺寸
        w = img.get("w") or img.get("css_w") or 0
        h = img.get("h") or img.get("css_h") or 0
        if max(w, h) and max(w, h) < min_px:
            continue
        if not src.lower().split("?")[0].endswith(IMAGE_EXT) and "?" not in src:
            continue
        seen.add(key)
        out.append({"src": src, "alt": img.get("alt", ""), "w": w, "h": h,
                    "css": f"{img.get('css_w', 0)}x{img.get('css_h', 0)}",
                    "cls": img.get("cls", ""), "page": base})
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


def find_series_pages(series_url: str, links: list[dict], limit: int = 3) -> list[dict]:
    """从产品总览页里找出同形的系列子页。

    谷雨的产品总览在 product/1.html，各系列是 product/2.html、product/3.html、product/9.html。
    它们路径同形、只差数字段，所以按"目录相同 + 文件名数字位通配"来认，
    比按链接文字猜通用得多——而且这样拿到的每个系列页，正好对应卡片的一页产品。

    返回 [{url, name}]，name 取链接文字（就是系列名）。
    """
    base = series_url.rsplit("/", 1)[0] + "/" if "/" in series_url else ""
    stem = series_url.rsplit("/", 1)[-1]
    pattern = re.compile("^" + re.escape(base) + re.sub(r"\d+", r"\\d+", re.escape(stem)) + "$")

    out: list[dict] = []
    seen: set[str] = set()
    for link in links:
        href = link.get("href") or ""
        if href == series_url or href in seen:
            continue
        if pattern.match(href):
            seen.add(href)
            out.append({"url": href, "name": (link.get("text") or "").strip()})
        if len(out) >= limit:
            break
    return out


def crawl_site(cfg: Config, site_url: str, *, max_pages: int = 6) -> dict:
    """抓首页 + 语义页。返回 {home, pages, semantic, images}。"""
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
        result["semantic"] = semantic

        for role, url in list(semantic.items())[:max_pages]:
            page = crawler.visit(url)
            result["pages"][role] = page
            if not page.ok:
                result["errors"].append({"url": url, "error": page.error})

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
