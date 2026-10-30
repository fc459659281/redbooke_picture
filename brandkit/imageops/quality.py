"""图片质量启发式：不依赖 OCR / 视觉模型的"顶部有没有压字"近似。"""

from __future__ import annotations


def top_edge(path) -> float | None:
    """顶部 18% 的边缘密度（0-255）。用来判"这张图上面是不是压了字"。

    营销海报的标题、品牌 logo、平台角标都堆在顶部；干净人像的顶部通常是纯背景。
    实测韩束 30 张代言人候选：干净人像 **5.5**，最终选中的那张海报 **17.2**，
    带京东角标的高达 25~52。不用 OCR、也不依赖视觉模型（那个额度常年不够）。

    返回值放进候选记录里，由 `assign.score_for_slot` 按槽位的 prefer_clean 决定扣分。
    """
    try:
        from PIL import Image, ImageFilter, ImageStat

        with Image.open(path) as im:
            g = im.convert("L")
            g.thumbnail((220, 400))
            e = g.filter(ImageFilter.FIND_EDGES)
            w, h = e.size
            band = e.crop((0, 0, w, max(1, int(h * 0.18))))
            return round(ImageStat.Stat(band).mean[0], 1)
    except Exception:
        return None
