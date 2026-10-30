"""按槽位比例预裁图片。

为什么要在渲染前裁，而不是靠 CSS 的 object-fit：
  模板的槽位比例和官网图的比例对不上（产品槽 0.87，官网产品图 0.76；
  封面槽 0.53，官网几乎没有这种比例）。`cover` 会裁掉内容，`contain` 会留白，
  两个都不对，而且裁多少只有渲染后才知道。
  统一在预处理阶段裁准，`cover`/`contain` 就都无所谓了，界面所见即成品。

原图保留在 `images/`，裁剪产物进 `images/cropped/`。
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageColor, ImageFilter

from ..slots import Slot

JPEG_QUALITY = 92


def _has_alpha(img: Image.Image) -> bool:
    return img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)


def crop_to_ratio(img: Image.Image, ratio: float) -> Image.Image:
    """居中裁剪到指定宽高比。不缩放、不拉伸，只裁。"""
    w, h = img.size
    current = w / h
    if abs(current - ratio) < 0.005:
        return img
    if current > ratio:  # 太宽 → 裁两边
        new_w = max(1, round(h * ratio))
        left = (w - new_w) // 2
        return img.crop((left, 0, left + new_w, h))
    new_h = max(1, round(w / ratio))  # 太高 → 裁上下
    top = (h - new_h) // 2
    return img.crop((0, top, w, top + new_h))


def fit_to_pixels(img: Image.Image, target_px: tuple[int, int], scale: int = 2) -> Image.Image:
    """缩到渲染尺寸的 scale 倍。只缩不放，避免把小图糊大。"""
    tw, th = target_px
    if not tw or not th:
        return img
    want_w, want_h = tw * scale, th * scale
    if img.width <= want_w and img.height <= want_h:
        return img
    factor = min(want_w / img.width, want_h / img.height)
    size = (max(1, round(img.width * factor)), max(1, round(img.height * factor)))
    return img.resize(size, Image.LANCZOS)


def contain_on_matte(
    img: Image.Image,
    target_px: tuple[int, int],
    scale: int,
    matte: str,
) -> Image.Image:
    """把整张图放进目标画布，不裁内容，空白处填 matte 底色。

    品牌素材里的产品/人像常常是 3:4 甚至更窄的竖图，而产品槽是 255:293。
    按槽位比例居中预裁会从上下各切掉一截，人物头顶/脚部就没了——这是
    德玛纳那套四季素材实际踩到的。contain 会把人像整体缩小，用卡片底色
    补两侧，头脚完整；matte 默认取 content.meta.colors.bg，与页面同色。
    """
    tw, th = target_px
    if not tw or not th:
        return img
    want_w, want_h = tw * scale, th * scale
    # contain 允许放大：素材卡裁出来的产品图只有 ~293x404，目标要 510x586。
    # 放大用 LANCZOS，再对放大超过 15% 的图轻锐化一次，避免发虚。
    factor = min(want_w / img.width, want_h / img.height)
    size = (max(1, round(img.width * factor)), max(1, round(img.height * factor)))
    resized = img.resize(size, Image.LANCZOS)
    if factor > 1.15:
        resized = resized.filter(
            ImageFilter.UnsharpMask(radius=1.1, percent=45, threshold=3)
        )
    canvas = Image.new("RGB", (want_w, want_h), ImageColor.getrgb(matte))
    canvas.paste(resized.convert("RGB"), ((want_w - size[0]) // 2, (want_h - size[1]) // 2))
    return canvas


def prepare_slot_image(
    src: str | Path,
    dst_dir: str | Path,
    slot: Slot,
    *,
    scale: int = 2,
    quality: int = JPEG_QUALITY,
    framing: str = "cover",
    matte: str = "#FFFFFF",
) -> Path:
    """把一张原图处理成某个槽位可直接用的图。返回产物路径。

    slot.crop=False（logo）：保持原始比例与透明度，只做尺寸收敛。
    framing="cover"   ：居中裁到槽位比例，再收敛尺寸（默认，产品瓶罐这类没问题）。
    framing="contain" ：完整图放进槽位，不裁内容，空白填 matte 底色。品牌素材里的
                        人像用它，避免按 255:293 预裁时切掉头顶/脚部。
    """
    src = Path(src)
    dst_dir = Path(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)

    with Image.open(src) as raw:
        img = raw.convert("RGBA") if _has_alpha(raw) else raw.convert("RGB")
        if not slot.crop:
            img = fit_to_pixels(img, slot.target_px, scale)
            keep_alpha = True
        elif framing == "contain":
            img = contain_on_matte(img, slot.target_px, scale, matte)
            keep_alpha = False
        else:
            img = crop_to_ratio(img, slot.ratio)
            img = fit_to_pixels(img, slot.target_px, scale)
            keep_alpha = _has_alpha(img)

        if keep_alpha:
            dst = dst_dir / f"slot_{slot.id}.png"
            img.save(dst, "PNG", optimize=True)
        else:
            dst = dst_dir / f"slot_{slot.id}.jpg"
            img.convert("RGB").save(dst, "JPEG", quality=quality, optimize=True, progressive=True)
    return dst


def placeholder_note(slot: Slot) -> str:
    """占位块上显示什么。写明这一格该放什么，而不是留个空白。"""
    return f"{slot.label}"
