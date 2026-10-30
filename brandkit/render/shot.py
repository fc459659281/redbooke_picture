"""Playwright 渲染：实测 + 截图。

三个刻意的选择：
  * 等待用 `domcontentloaded` + 轮询 `document.fonts.status`，**不用 `networkidle`**
    ——后者会卡在字体/图片请求上，网络一慢就假死
  * 截图前注入样式关掉过渡与动画，保证像素回归是确定性的
  * 工具栏在截图时隐藏（它是 position:fixed，可能压到卡片上）
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from playwright.sync_api import Page, sync_playwright

from ..config import Config
from ..slots import Slot

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

# 视口必须宽于 900，否则会触发 v2.css 末尾的 @media (max-width: 900px)
VIEWPORT = {"width": 1920, "height": 2000}

# 溢出检测用的文本元素清单。
# 关键：这些选择器**在谷雨原版成品里也存在**，基准和生成才能用同一把尺子量。
# 不要改成 [data-emit]——原版没有这个属性，量基准会得到空集。
TEXT_SELECTORS = (
    ".cover-header-left, .cover-header-right, .cover-main-title, .cover-brand-name, "
    ".header-title, .page-num, .story-text-box, .h-year, .h-title, .h-desc, .item-label"
)

_FREEZE_CSS = """
#toolbar, .editor-toolbar { display: none !important; }
*, *::before, *::after {
    transition: none !important;
    animation: none !important;
    caret-color: transparent !important;
}
[contenteditable="true"]:hover, [contenteditable="true"]:focus {
    outline: none !important;
    box-shadow: none !important;
}
"""


def _wait_ready(page: Page, timeout_ms: int = 30000) -> None:
    """等字体就绪 + 所有图片落地。字体不确定时渲染结果不可复现。"""
    page.wait_for_function("document.fonts.status === 'loaded'", timeout=timeout_ms)
    page.evaluate(
        """() => Promise.all(Array.from(document.images).map(img => {
            if (img.complete && img.naturalWidth > 0) return null;
            return new Promise(r => { img.onload = r; img.onerror = r; });
        }))"""
    )
    page.wait_for_timeout(250)  # 布局落定


@contextmanager
def open_card(card_path: str | Path, cfg: Config) -> Iterator[Page]:
    """打开 card.html 并做 deterministic 预处理。"""
    card_path = Path(card_path).resolve()
    scale = int(cfg.output.scale)
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-web-security",
                "--allow-file-access-from-files",
                "--disable-features=IsolateOrigins,site-per-process",
                "--force-color-profile=srgb",
            ],
        )
        try:
            ctx = browser.new_context(
                viewport=VIEWPORT,
                device_scale_factor=scale,
                user_agent=UA,
                reduced_motion="reduce",
            )
            page = ctx.new_page()
            page.goto(f"file://{card_path.as_posix()}")
            page.wait_for_load_state("domcontentloaded")
            page.add_style_tag(content=_FREEZE_CSS)
            _wait_ready(page)
            yield page
        finally:
            browser.close()


def measure_slots(page: Page, slots: list[Slot]) -> dict[str, dict]:
    """量每个槽位**容器**的渲染尺寸。

    量容器而不是 img：容器尺寸不随图片内容变化，才是可复现的回归基准。
    """
    payload = [
        {"id": s.id, "page": s.page, "selector": s.selector, "ratio": s.ratio}
        for s in slots
    ]
    raw = page.evaluate(
        """(items) => {
            const slides = Array.from(document.querySelectorAll('.slide'));
            return items.map(it => {
                const slide = slides[it.page - 1];
                if (!slide) return { id: it.id, found: false, reason: 'slide 不存在' };
                const el = slide.querySelector(it.selector);
                if (!el) return { id: it.id, found: false, reason: '选择器没命中: ' + it.selector };
                const r = el.getBoundingClientRect();
                return {
                    id: it.id, found: true,
                    w: Math.round(r.width), h: Math.round(r.height),
                    ratio: +(r.width / r.height).toFixed(4),
                    target_ratio: it.ratio,
                };
            });
        }""",
        payload,
    )
    return {r["id"]: r for r in raw}


def measure_text_fit(page: Page, slides: int = 0) -> list[dict]:
    """量每一页的文字有没有被裁掉，以及还剩多少余量。

    为什么不用 `slide.scrollHeight > clientHeight`：这个模板的 `.story-container`
    高度是 100%，而父级高度又是内容撑的，于是容器盒子比可用空间大出一两百 px，
    但它的子元素（图 + 文字）实际只占其中一部分，画出来完全放得下。
    那个"整页溢出"从原版成品起就存在（122px），是盒子虚高，不是裁切。

    真正会导致导出的图上缺字的，只有一件事：**元素的底边越过了页底**。
    所以这里量的是它，并顺带给出还能再放多少 px（headroom）——
    有了余量数据，文案字数预算就不用拍脑袋。
    """
    return page.evaluate(
        """(sels) => {
            const out = [];
            Array.from(document.querySelectorAll('.slide')).forEach((slide, i) => {
                const sb = slide.getBoundingClientRect();
                const clipped = [], truncated = [], offpage = [], clamped = [];
                // 余量 = 页底 到 **最低**那个文字元素底边 的距离。
                // 取最低（max bottom），不是最高——取最高得到的是标题到页底的距离，没有意义。
                let lowest = -Infinity;
                slide.querySelectorAll(sels).forEach(el => {
                    const r = el.getBoundingClientRect();
                    if (r.height <= 0) return;
                    const name = el.getAttribute('data-emit')
                        || (el.className && String(el.className).split(' ')[0])
                        || el.tagName.toLowerCase();
                    const over = r.bottom - sb.bottom;
                    if (over > 1) {
                        clipped.push({ where: name, over_px: Math.round(over) });
                    } else {
                        lowest = Math.max(lowest, r.bottom);
                    }
                    // 横向越界：元素被推出页面的左右边缘，导出时整块内容直接消失。
                    // 光看"文字超出自己的盒子"（下面的 ellipsis 检测）抓不到这种情况：
                    // 盒子跟着文字一起被撑宽了，scrollWidth === clientWidth。
                    const ox = Math.max(sb.left - r.left, r.right - sb.right);
                    if (ox > 1) {
                        offpage.push({ where: name, over_px: Math.round(ox) });
                    }
                    // 横向：nowrap + ellipsis 的元素被截成省略号
                    const sx = el.scrollWidth - el.clientWidth;
                    if (sx > 1 && getComputedStyle(el).whiteSpace === 'nowrap') {
                        truncated.push({ where: name, over_px: sx, text: (el.innerText || '').trim() });
                    }
                    // 纵向：-webkit-line-clamp 的元素行数超出后被截（产品名超过两行）。
                    // 不能直接比 scrollHeight 和 clientHeight——行高压得紧时字形本身就会
                    // 溢出内容盒，两行的名字也会被判成"被截"（实测 lh 1.15 时 12 个全中）。
                    // 临时摘掉 clamp 量自然高度，才分得清"真的多了几行"和"行高紧"。
                    const clamp = getComputedStyle(el).webkitLineClamp;
                    if (clamp && clamp !== 'none') {
                        const prev = el.style.webkitLineClamp;
                        el.style.webkitLineClamp = 'none';
                        const natural = el.scrollHeight;
                        el.style.webkitLineClamp = prev;
                        const sy = natural - el.clientHeight;
                        if (sy > 1) {
                            clamped.push({ where: name, over_px: sy, text: (el.innerText || '').trim() });
                        }
                    }
                });
                out.push({
                    slide: i + 1,
                    headroom_px: lowest === -Infinity ? Math.round(sb.height)
                                                      : Math.round(sb.bottom - lowest),
                    clipped, truncated, offpage, clamped,
                    phantom_px: Math.max(0, slide.scrollHeight - slide.clientHeight),
                });
            });
            return out;
        }""",
        TEXT_SELECTORS,
    )


def measure_overflow(page: Page) -> list[dict]:
    """只报真正的问题：文字被页底裁掉、或被截成省略号。

    容器虚高（phantom）单独放在 measure_text_fit 里，不算问题。
    诊断信息带上 data-emit 路径，便于直接定位到字段。
    """
    fit = measure_text_fit(page)
    out: list[dict] = []
    for page_fit in fit:
        for c in page_fit["clipped"]:
            out.append({"slide": page_fit["slide"], "where": c["where"],
                        "axis": "y", "over": c["over_px"], "kind": "文字被页底裁掉"})
        for t in page_fit["truncated"]:
            out.append({"slide": page_fit["slide"], "where": t["where"],
                        "axis": "x", "over": t["over_px"], "kind": "文字被截成省略号"})
        for c in page_fit["clamped"]:
            out.append({"slide": page_fit["slide"], "where": c["where"],
                        "axis": "y", "over": c["over_px"], "kind": "文字超过两行被截"})
        for o in page_fit["offpage"]:
            out.append({"slide": page_fit["slide"], "where": o["where"],
                        "axis": "x", "over": o["over_px"], "kind": "元素越出页面左右缘"})
    return out


def diagnose_overflow(page: Page, slide_index: int) -> list[dict]:
    """定位具体是哪几个元素超出了该页的底边。用于排查"整页溢出"。

    返回按超出量排序的元素清单，含它自己的几何数据。
    """
    return page.evaluate(
        """(idx) => {
            const slide = document.querySelectorAll('.slide')[idx];
            if (!slide) return [];
            const sb = slide.getBoundingClientRect();
            const out = [];
            slide.querySelectorAll('*').forEach(el => {
                const r = el.getBoundingClientRect();
                if (r.height <= 0) return;
                const over = r.bottom - sb.bottom;
                const overX = r.right - sb.right;
                if (over > 1 || overX > 1) {
                    out.push({
                        tag: el.tagName.toLowerCase(),
                        cls: String(el.className || '').slice(0, 40),
                        emit: el.getAttribute && el.getAttribute('data-emit'),
                        rect: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
                        over_y: Math.round(over), over_x: Math.round(overX),
                    });
                }
            });
            return out.sort((a, b) => (b.over_y + b.over_x) - (a.over_y + a.over_x)).slice(0, 12);
        }""",
        slide_index,
    )


def capture(
    cfg: Config,
    card_path: str | Path,
    out_dir: str | Path,
    slots: list[Slot],
    *,
    export_jpeg: bool | None = None,
) -> dict:
    """截每一页为 PNG（可选 JPEG）。返回实测报告。

    报告长这样：
      {"pages": [...], "slots": {...}, "overflow": [...], "missing": [...]}
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    want_jpeg = cfg.output.export_jpeg if export_jpeg is None else export_jpeg
    quality = int(cfg.output.jpeg_quality)

    with open_card(card_path, cfg) as page:
        slot_rects = measure_slots(page, slots)
        overflow = measure_overflow(page)
        text_fit = measure_text_fit(page)

        n_slides = page.evaluate("document.querySelectorAll('.slide').length")
        page_files: list[str] = []
        for i in range(n_slides):
            slide = page.query_selector_all(".slide")[i]
            png = out_dir / f"page_{i + 1:02d}.png"
            slide.screenshot(path=str(png), type="png")
            page_files.append(png.name)
            if want_jpeg:
                slide.screenshot(
                    path=str(png.with_suffix(".jpg")), type="jpeg", quality=quality
                )

    missing = [sid for sid, r in slot_rects.items() if not r.get("found")]
    drift = []
    for sid, r in slot_rects.items():
        if not r.get("found"):
            continue
        declared = r.get("target_ratio")
        if declared and abs(r["ratio"] - declared) > 0.02:
            drift.append(
                {"id": sid, "actual": r["ratio"], "declared": declared,
                 "rendered": f"{r['w']}x{r['h']}"}
            )

    return {
        "pages": page_files,
        "slides": n_slides,
        "slots": slot_rects,
        "overflow": overflow,
        # 每页文字余量：还能再放多少 px 才碰到页底。
        # 有了它，字数预算就是量出来的，不是拍的。
        "text_fit": text_fit,
        "missing": missing,
        "ratio_drift": drift,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
