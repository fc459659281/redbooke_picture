"""品牌主色的模型兜底。

logo 是黑白字标时（谷雨的 logo 就是纯黑），素材里根本没有色相可提取——
`palette.dominant_color` 会返回 None，不猜。这时才问一次模型：
"这个品牌的官方主色是什么"。品牌常用色是它见过的公开信息，比按品类猜准。

和 `nav_classify` 同一个思路：规则能定就不调，规则定不了才调，且只信可校验的结果。
模型给的颜色仍要过 `palette.refined()`——饱和的官方色会被压成同一套版面色，
不会直接铺到 600×800 的页面上。
"""

from __future__ import annotations

from ..colors import parse_hex
from .client import AIClient
from .prompts import brand_color_prompt

RGB = tuple[int, int, int]


def ask(client: AIClient, brand: str) -> tuple[RGB, str] | None:
    """返回 (rgb, 原始字符串)；模型不确定或给了非法值时返回 None。"""
    if not brand.strip():
        return None
    payload = client.chat_json(
        brand_color_prompt(brand),
        stage="brand_color",
        max_tokens=200,
        temperature=0.0,
    )
    raw = payload.get("color")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        rgb = parse_hex(raw)
    except ValueError:
        return None
    # 纯黑/纯白当"主色"没有意义，等于没答
    if rgb in {(0, 0, 0), (255, 255, 255)}:
        return None
    return rgb, raw.strip()
