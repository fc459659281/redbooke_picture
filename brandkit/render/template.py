"""把 content.json 渲染成 card.html。

样式（templates/v2.css）与编辑器脚本（templates/editor.js）都以**内联**方式
写进 card.html：卡片本身要能单独拿走、单独打开，不依赖工作台。

唯一的例外是字体——fonts.css 里的 woff2 按相对路径引用，所以字体用 <link> 指过去，
href 从 card.html 所在目录反算。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from ..colors import theme_vars
from ..config import Config
from ..slots import build_slots, pages_in_content, slots_for_content, total_pages

DEFAULT_COVER_TITLE = "每天认识一个品牌"


def _relpath_from(target_dir: Path, dest: Path) -> str:
    """从 target_dir 看 dest 的相对路径，统一成正斜杠（HTML 里用）。"""
    try:
        return os.path.relpath(dest, target_dir).replace("\\", "/")
    except ValueError:  # 跨盘符
        return dest.as_uri()


def _versioned_src(src: str, card_dir: Path) -> str:
    """给本地图片 URL 加 ?v=mtime，避免浏览器缓存住上一次的裁切图。

    换图后 card.html 会带新的 ?t 重载，但 <img> 的路径一直是
    `images/cropped/slot_cover_hero_1.jpg`。浏览器按旧缓存显示旧图，
    预览里就会"明明换了图、页面还是旧图"；导出的 Playwright 是新进程，
    所以成品 PNG 又是对的。加版本号让预览和成品一致。
    """
    if not src or src.startswith(("http://", "https://", "data:", "//")):
        return src
    p = Path(src)
    if not p.is_absolute():
        p = card_dir / src
    try:
        version = int(p.stat().st_mtime)
    except OSError:
        return src
    sep = "&" if "?" in src else "?"
    return f"{src}{sep}v={version}"


def build_environment(cfg: Config) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(cfg.templates_dir)),
        autoescape=select_autoescape(["html", "j2"]),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    return env


def resolve_theme(cfg: Config, content: dict) -> dict[str, str]:
    """品牌配色。content.meta 里没给就用 config 的兜底色。

    除四个主色外，还注入由 slots.py 决定的槽位比例——产品格的高度必须钉死，
    否则产品少的页格子会被撑高，和预裁比例对不上。
    """
    meta = content.get("meta") or {}
    theme = meta.get("colors") or {}
    theme_color = theme.get("theme") or cfg.theme.fallback_theme
    accent_color = theme.get("accent") or cfg.theme.fallback_accent
    bg_color = theme.get("bg") or cfg.theme.fallback_bg
    box_bg = theme.get("box_bg") or "#FFFFFF"
    variables = theme_vars(theme_color, accent_color, bg_color, box_bg)

    from ..slots import PX_PRODUCT

    variables["--product-ratio"] = f"{PX_PRODUCT[0]} / {PX_PRODUCT[1]}"
    return variables


def render_card(
    cfg: Config,
    content: dict,
    *,
    out_path: str | Path,
    images: dict[str, str] | None = None,
) -> Path:
    """渲染 card.html。

    content   文字与结构（见 docs/设计决策.md 的数据契约）
    images    {slot_id: 相对 card.html 的图片路径}；缺的槽会走占位
    out_path  输出 HTML 路径
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    page_count = pages_in_content(content)
    product_pages = page_count or int(cfg.template.product_pages)
    # 槽位表从实际内容反推，与 capture() 用同一份，标签/比例才对得上
    slot_list = slots_for_content(content) if page_count else build_slots(product_pages)
    slots = {s.id: s for s in slot_list}
    slot_meta = [
        {"id": s.id, "page": s.page, "label": s.label, "required": s.required,
         "ratio": s.ratio, "selector": s.selector, "role": s.role}
        for s in slots.values()
    ]

    # content 里给的图片路径直接可用；补上槽位总数和页面清单。
    # 本地图加 mtime 版本号，防止 iframe 预览缓存住上一次的裁切图。
    img_map = {
        sid: _versioned_src(src, out_path.parent)
        for sid, src in (images or {}).items()
    }
    for slot_id in slots:
        if slot_id not in img_map:
            src = ((content.get("images") or {}).get(slot_id))
            if src:
                img_map[slot_id] = _versioned_src(src, out_path.parent)

    brand = dict(content.get("brand") or {})
    brand.setdefault("name", "未命名品牌")
    brand.setdefault("cover_title", DEFAULT_COVER_TITLE)
    brand.setdefault("cover_label", "")

    # 封面品牌名行显不显示。
    # 默认规则：有 logo 就不显示（多数中文品牌的 logo 本身就是字标，
    # 再写一遍品牌名会变成"谷雨 谷雨"），没 logo 就必须显示，否则封面没有品牌名。
    # content.brand.show_name_line 可显式覆盖；工作台上也能一键切换。
    show_name_line = brand.get("show_name_line")
    if show_name_line is None:
        show_name_line = not img_map.get("cover_logo")
    brand["show_name_line"] = bool(show_name_line)

    meta_in = dict(content.get("meta") or {})
    n_pages = total_pages(product_pages)
    # 每页右上角编号：第 2 页起从 01 开始
    default_numbers = [f"{i:02d}" for i in range(1, n_pages)]
    given = meta_in.get("page_numbers") or []
    page_numbers = [
        (given[i] if i < len(given) and given[i] else default_numbers[i])
        for i in range(len(default_numbers))
    ]

    meta = {
        "title": meta_in.get("title") or f"小红书商业模板-{brand['name']}品牌",
        "account_name": meta_in.get("account_name") or cfg.account_name,
        "font_css_href": _relpath_from(out_path.parent, cfg.path(cfg.fonts.css)),
        "product_pages": product_pages,
        "total_pages": n_pages,
    }

    env = build_environment(cfg)
    template = env.get_template("v2_card.html.j2")
    base_css = cfg.path("templates", "v2.css").read_text(encoding="utf-8")
    editor_js = cfg.path("templates", "editor.js").read_text(encoding="utf-8")

    # 槽位清单注入编辑器脚本，便于工作台核对
    editor_js = (
        "window.__SLOTS__ = " + json.dumps(slot_meta, ensure_ascii=False) + ";\n" + editor_js
    )

    html = template.render(
        brand=brand,
        show_name_line=brand["show_name_line"],
        story=content.get("story") or {},
        timeline=content.get("timeline") or {"nodes": []},
        products=content.get("products") or {"pages": []},
        images=img_map,
        slots=slots,
        theme=resolve_theme(cfg, content),
        meta=meta,
        page_numbers=page_numbers,
        base_css=base_css,
        editor_js=editor_js,
    )

    out_path.write_text(html, encoding="utf-8")
    return out_path
