"""从谷雨成品 HTML 反推出验证夹具：文字 + 图片。

不从 HTML 手抄文字，而是让浏览器把文字和图片地址读出来——手抄一定会错，
而这个夹具是"复现谷雨"的基准，错了后面全部白验。

产出：
  fixtures/谷雨.content.json   文案与结构
  fixtures/谷雨.images.json    {槽位id: 本地图片路径}
  fixtures/sources/guyu/       下载下来的原图
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SOURCE = ROOT / "小红书商业模板-谷雨品牌.html"
FIXTURES = ROOT / "fixtures"
SOURCES = FIXTURES / "sources" / "guyu"

# 文档顺序 → 槽位 id（与 brandkit.slots 的槽位表一一对应）
SLOT_ORDER = [
    "cover_logo",
    "cover_hero_1",
    "cover_hero_2",
    "story_hero",
    "timeline_1",
    *[f"product_{n:02d}" for n in range(1, 13)],
]

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

EXTRACT_JS = """() => {
    const txt = (sel, root) => {
        const el = (root || document).querySelector(sel);
        return el ? (el.innerText || '').trim() : null;
    };
    const slides = Array.from(document.querySelectorAll('.slide'));
    const cover = slides[0];
    const story = slides[1];
    const timeline = slides[2];
    const productSlides = slides.slice(3);

    const imgs = Array.from(document.querySelectorAll('img'))
        .map(i => ({ src: i.currentSrc || i.src, alt: i.alt || '' }));

    return {
        cover_label: txt('.cover-header-left', cover),
        account_name: txt('.cover-header-right', cover),
        cover_title: txt('.cover-main-title', cover),
        story_heading: txt('.header-title', story),
        story_text: txt('.story-text-box', story),
        timeline_heading: txt('.header-title', timeline),
        timeline_nodes: Array.from(timeline.querySelectorAll('.history-node')).map(n => ({
            year: (n.querySelector('.h-year') || {}).innerText || '',
            title: (n.querySelector('.h-title') || {}).innerText || '',
            desc: (n.querySelector('.h-desc') || {}).innerText || '',
            has_image: !!n.querySelector('.h-img-wrapper img')
        })),
        product_pages: productSlides.map(s => ({
            heading: (s.querySelector('.header-title') || {}).innerText || '',
            names: Array.from(s.querySelectorAll('.item-label')).map(e => e.innerText.trim())
        })),
        imgs: imgs
    };
}"""


def main() -> None:
    if not SOURCE.exists():
        raise SystemExit(f"找不到源文件: {SOURCE}")
    SOURCES.mkdir(parents=True, exist_ok=True)
    FIXTURES.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context(
            viewport={"width": 1920, "height": 2000}, user_agent=UA
        ).new_page()
        page.goto(f"file://{SOURCE.resolve().as_posix()}")
        page.wait_for_load_state("domcontentloaded")
        page.wait_for_timeout(1500)
        data = page.evaluate(EXTRACT_JS)
        browser.close()

    imgs = data.pop("imgs")
    print(f"抽出 {len(imgs)} 张图，时间轴 {len(data['timeline_nodes'])} 个节点，"
          f"产品页 {len(data['product_pages'])} 页")

    # --- 下载图片 ---
    mapping: dict[str, str] = {}
    with httpx.Client(timeout=40, follow_redirects=True, headers={"User-Agent": UA}) as client:
        for slot_id, img in zip(SLOT_ORDER, imgs):
            url = img["src"]
            ext = Path(url.split("?")[0]).suffix.lower()
            if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                ext = ".jpg"
            dest = SOURCES / f"{slot_id}{ext}"
            if dest.exists() and dest.stat().st_size > 1024:
                print(f"  已有 {dest.name}")
            else:
                try:
                    r = client.get(url)
                    r.raise_for_status()
                    if len(r.content) < 512:
                        raise ValueError(f"内容过小 {len(r.content)}B")
                    dest.write_bytes(r.content)
                    print(f"  下载 {dest.name}  <- {url[:70]}")
                except Exception as exc:
                    print(f"  x 失败 {slot_id}: {exc}  ({url[:70]})")
                    continue
            mapping[slot_id] = str(dest.relative_to(ROOT)).replace("\\", "/")

    # 时间轴图片挂到有图的那个节点上
    image_node = next(
        (i for i, n in enumerate(data["timeline_nodes"]) if n.get("has_image")), None
    )
    nodes = []
    for i, n in enumerate(data["timeline_nodes"]):
        nodes.append(
            {
                "year": n["year"],
                "title": n["title"],
                "desc": n["desc"],
                "image": "timeline_1" if i == image_node else None,
            }
        )

    # 产品名按 4 个一页切开
    flat_names = [n for pg in data["product_pages"] for n in pg["names"]]
    product_pages = []
    for pi, pg in enumerate(data["product_pages"]):
        items = []
        for j in range(4):
            idx = pi * 4 + j
            if idx >= len(flat_names):
                break
            items.append({"name": flat_names[idx], "slot": f"product_{idx + 1:02d}"})
        product_pages.append({"heading": pg["heading"], "items": items})

    content = {
        "brand": {
            "name": "谷雨",
            "name_en": "GUYU",
            "cover_title": data["cover_title"] or "每天认识一个品牌",
            "cover_label": data["cover_label"] or "",
        },
        "story": {"heading": data["story_heading"] or "品牌大事件", "text": data["story_text"] or ""},
        "timeline": {"heading": data["timeline_heading"] or "发展历程", "nodes": nodes},
        "products": {"pages": product_pages},
        "meta": {
            "account_name": data["account_name"] or "品牌收藏夹",
            "title": "小红书商业模板-谷雨品牌",
            "colors": {"theme": "#2D5A27", "accent": "#7BA872", "bg": "#F5F5F5"},
        },
        "_note": "由 tools/make_guyu_fixture.py 从 小红书商业模板-谷雨品牌.html 反推，用于复现验证",
    }

    (FIXTURES / "谷雨.content.json").write_text(
        json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (FIXTURES / "谷雨.images.json").write_text(
        json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"夹具已写入 {FIXTURES}")
    print(f"  图片映射 {len(mapping)}/{len(SLOT_ORDER)} 个槽位")


if __name__ == "__main__":
    main()
