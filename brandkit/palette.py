"""品牌配色：从官网物料里取品牌色，再把它调成一套能铺满整页的"高级"色板。

设计决策 §模板 早就写了这条路——"主题色从官网素材（logo…）提取，AI 只作兜底"——
但一直没落地：`content.meta.colors` 恒为空，于是每个品牌都落到 config 里的谷雨绿，
背景永远一样。这里把它补上。

两个刻意的选择：

  * **只认有颜色的像素。** 透明底、白底、黑字都不算品牌色。谷雨的 logo 是深绿字标，
    娇韵诗/韩束是红底白字——前者靠饱和度筛出来，后者靠像素占比筛出来。
    一整块中性黑白灰的 logo（很多极简字标）取不出色，就老实回退，不硬编。

  * **品牌主色不能直接当底色。** 印刷红/亮蓝铺满 600×800 会刺眼、显廉价。
    留住色相，把明度和饱和度压进一组固定区间：底近白的同色纸、主色压成深墨、
    辅色取中调。这组目标值不是拍的——是用谷雨现有成品色反推的
    （#2D5A27 / #7BA872 / 近白底，见 docs/设计决策.md）。

色板的结果写回 `content.meta.colors`，所以人工改过颜色之后不会被覆盖。
"""

from __future__ import annotations

import colorsys
from pathlib import Path

from PIL import Image

RGB = tuple[int, int, int]

# 取色时的过滤条件：太亮（白底）、太暗（黑字）、太灰（中性）都不算品牌色。
_HUE_BUCKETS = 24  # 每格 15°
_MIN_SAT = 0.12
_MIN_LIGHT = 0.10
_MAX_LIGHT = 0.90

# 目标区间：用谷雨的成品配色反推。
#   #2D5A27 → L 0.25 / S 0.40   #7BA872 → L 0.55 / S 0.29   底近白
_BG_L, _THEME_L, _ACCENT_L = 0.945, 0.235, 0.47
_BG_S = (0.10, 0.22)
_THEME_S = (0.12, 0.36)
_ACCENT_S = (0.15, 0.45)
_MIN_TEXT_CONTRAST = 7.0  # 主题字压在底色上，至少 7:1


def to_hex(rgb: RGB) -> str:
    r, g, b = (max(0, min(255, round(c))) for c in rgb)
    return f"#{r:02X}{g:02X}{b:02X}"


def _hls(rgb: RGB) -> tuple[float, float, float]:
    r, g, b = rgb
    h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
    return h, l, s


def _from_hls(h: float, l: float, s: float) -> RGB:
    r, g, b = colorsys.hls_to_rgb(h % 1.0, max(0.0, min(1.0, l)), max(0.0, min(1.0, s)))
    return round(r * 255), round(g * 255), round(b * 255)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def luminance(rgb: RGB) -> float:
    """WCAG 相对亮度。"""
    def channel(c: float) -> float:
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: RGB, b: RGB) -> float:
    la, lb = luminance(a), luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def dominant_color(path: str | Path, *, min_share: float = 0.05) -> tuple[RGB, float] | None:
    """从一张物料（logo 优先）里取品牌色。取不出就返回 None，不猜。

    返回 (rgb, 占比)。占比 = 该色相桶的像素 / 全部像素，供报告说明"凭什么取这个色"。
    """
    try:
        with Image.open(path) as im:
            im = im.convert("RGBA")
            im.thumbnail((96, 96))
            data = im.getcolors(1 << 16)  # 颜色太多时返回 None
    except (OSError, ValueError):
        return None
    if not data:
        return None

    total = sum(count for count, _ in data) or 1
    buckets: dict[int, list[tuple[int, int, int, int, float]]] = {}
    for count, (r, g, b, a) in data:
        if a < 200:  # 透明底
            continue
        h, l, s = _hls((r, g, b))
        if not (_MIN_LIGHT <= l <= _MAX_LIGHT) or s < _MIN_SAT:
            continue
        buckets.setdefault(int(h * _HUE_BUCKETS) % _HUE_BUCKETS, []).append(
            (count, r, g, b, s)
        )
    if not buckets:
        return None

    # 像素最多的色相桶，再取桶里出现最多的那个具体颜色——
    # 对桶取平均会把亮部和暗部混成灰，反而丢掉品牌色。
    bucket = max(buckets.values(), key=lambda px: sum(p[0] for p in px))
    count, r, g, b, _s = max(bucket, key=lambda p: p[0])
    share = sum(p[0] for p in bucket) / total
    if share < min_share:
        return None
    return (r, g, b), share


def refined(brand: RGB) -> dict[str, str]:
    """品牌主色 → 一套整页可用的色板（底 / 主 / 辅 / 卡片白）。"""
    h, _l, s = _hls(brand)
    theme = _from_hls(h, _THEME_L, _clamp(s * 0.50, *_THEME_S))
    bg = _from_hls(h, _BG_L, _clamp(0.10 + s * 0.14, *_BG_S))
    accent = _from_hls(h, _ACCENT_L, _clamp(s * 0.55, *_ACCENT_S))

    # 深色主题理论上都够，但青色、黄色这类明度高的色相在固定 L 下会偏亮，兜一下底。
    light = _THEME_L
    while contrast_ratio(theme, bg) < _MIN_TEXT_CONTRAST and light > 0.12:
        light -= 0.01
        theme = _from_hls(h, light, _clamp(s * 0.50, *_THEME_S))

    return {
        "theme": to_hex(theme),
        "accent": to_hex(accent),
        "bg": to_hex(bg),
        "box_bg": "#FFFFFF",
    }


def _logo_path(sources: dict, content: dict) -> Path | None:
    raw = (sources or {}).get("cover_logo") or ((content.get("images") or {}).get("cover_logo"))
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_file() else None


def apply(content: dict, sources: dict | None = None,
          brand_rgb: RGB | None = None) -> dict:
    """把品牌色板写进 content.meta.colors（已有的人工配色不动）。返回取色依据。

    取色优先级：content 里已有的 → 封面 logo 的主色 → brand_rgb（模型兜底，见
    ai/brand_color.py）→ 全都没有就保持 config 兜底，不硬编一个假品牌色。
    """
    meta = content.setdefault("meta", {})
    colors = dict(meta.get("colors") or {})
    info: dict = {"source": "content", "brand_color": None, "colors": colors}

    if not all(colors.get(k) for k in ("theme", "accent", "bg")):
        logo = _logo_path(sources or {}, content)
        picked = dominant_color(logo) if logo else None
        brand: RGB | None = None
        if picked:
            brand, share = picked
            info = {"source": "logo", "logo": str(logo), "share": round(share, 3)}
        elif brand_rgb:
            brand = brand_rgb
            info = {"source": "model"}
        else:
            info = {"source": "fallback"}
        if brand:
            for key, value in refined(brand).items():
                colors.setdefault(key, value)
            info["brand_color"] = to_hex(brand)
        info["colors"] = colors

    if colors:
        meta["colors"] = colors
    return info
