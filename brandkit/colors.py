"""颜色工具。

为什么要这个模块：模板里除了 `:root` 的四个变量，还散着一批**派生色字面量**
（hover 色、半透明叠色、封面渐变浅底）。换品牌时只改 `:root` 会让这些地方
留在上一个品牌的颜色上——珀莱雅主题是纯黑、hover 却还是 YSL 的金色 `#d4af37`，
就是这么来的。这里统一按主题色重算。

公式不是拍的：`tint` 与 `lighten` 的参数是用谷雨自身的配色对
（theme #2D5A27 → 封面浅底 #edf4eb，accent #7BA872 → hover #8cc083）反解出来的，
`selftest()` 会验证误差在容差内。
"""

from __future__ import annotations

import colorsys

RGB = tuple[int, int, int]


def parse_hex(value: str) -> RGB:
    s = value.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) == 8:  # 丢掉 alpha
        s = s[:6]
    if len(s) != 6:
        raise ValueError(f"不是合法的十六进制颜色: {value!r}")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def to_hex(rgb: RGB) -> str:
    r, g, b = (max(0, min(255, round(c))) for c in rgb)
    return f"#{r:02X}{g:02X}{b:02X}"


def rgba_str(value: str | RGB, alpha: float) -> str:
    r, g, b = parse_hex(value) if isinstance(value, str) else value
    return f"rgba({r}, {g}, {b}, {round(alpha, 3):g})"


def _hls(value: str | RGB) -> tuple[float, float, float]:
    r, g, b = parse_hex(value) if isinstance(value, str) else value
    h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
    return h, l, s


def _from_hls(h: float, l: float, s: float) -> RGB:
    r, g, b = colorsys.hls_to_rgb(h, max(0.0, min(1.0, l)), max(0.0, min(1.0, s)))
    return round(r * 255), round(g * 255), round(b * 255)


def tint(value: str, lightness: float = 0.937, sat_scale: float = 0.75) -> str:
    """主题色 → 同色相的极浅底色（封面渐变用）。

    灰色/黑色主题（饱和度为 0）会自然退化成中性浅灰，不需要特判。
    """
    h, _l, s = _hls(value)
    return to_hex(_from_hls(h, lightness, s * sat_scale))


def lighten(value: str, amount: float = 0.08, sat_scale: float = 1.0) -> str:
    """accent → hover 色。亮一点、略饱和一点。"""
    h, l, s = _hls(value)
    return to_hex(_from_hls(h, l + amount, s * sat_scale))


def theme_vars(theme: str, accent: str, bg: str = "#F5F5F5", box_bg: str = "#FFFFFF") -> dict[str, str]:
    """生成一套完整的 CSS 变量，含所有派生色。

    模板 CSS 里不再出现任何品牌相关的字面量。
    """
    return {
        "--theme-color": theme,
        "--accent-color": accent,
        "--bg-color": bg,
        "--box-bg": box_bg,
        # 半透明叠色（hover 描边、页码底色等）
        "--theme-a15": rgba_str(theme, 0.15),
        "--accent-a15": rgba_str(accent, 0.15),
        "--accent-a40": rgba_str(accent, 0.40),
        "--accent-a50": rgba_str(accent, 0.50),
        # hover 亮色
        "--accent-hover": lighten(accent, 0.08),
        # 封面渐变浅底
        "--tint": tint(theme),
    }


def selftest() -> None:
    """用谷雨自己的配色对反解验证公式。误差超过容差就直接报错——颜色漂了不该静默。"""
    cases = [
        ("tint", tint("#2D5A27"), "#EDF4EB", 24),
        ("lighten", lighten("#7BA872"), "#8CC083", 16),
    ]
    for name, got, want, tol in cases:
        gr, gg, gb = parse_hex(got)
        wr, wg, wb = parse_hex(want)
        delta = max(abs(gr - wr), abs(gg - wg), abs(gb - wb))
        status = "OK " if delta <= tol else "偏差过大"
        print(f"  {status} {name:<8} 算出 {got} 期望 {want} 最大通道差 {delta} (容差 {tol})")
        if delta > tol:
            raise AssertionError(f"{name} 公式漂了：{got} vs {want}")


if __name__ == "__main__":  # pragma: no cover
    selftest()
