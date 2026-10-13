"""17 个图片槽位的定义。

比例全部来自 baseline 实测（不是从 CSS 的 aspect-ratio 推的——`.product-card .box-4-3`
的 flex-grow 会覆盖 aspect-ratio，推定值会算错裁剪量）。

这份定义同时是四件事的单一真相来源：
  1. 模板渲染时要排几个槽
  2. 预裁图片的目标比例
  3. 回归比对时每个槽应该多大（量**容器**，容器尺寸不随图片变化）
  4. AI / 人工选图时的语义约束
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Fit = Literal["cover", "contain"]

# --- baseline 实测 ---
# 原版（谷雨成品）量到的值，第 2 页及之后的槽位以它为准。
PX_COVER_LOGO_BAR = (520, 120)
PX_STORY_HERO = (530, 490)
PX_TIMELINE = (200, 150)
PX_PRODUCT = (255, 293)

# 封面主视觉：v2 **有意改版**后的值。
# 原版是 266x502；v2 在 logo 条下加了一行品牌名，主视觉高度被压到 459。
# 这是设计决定（封面上必须有品牌名文字），不是回归偏差——所以不复用原版的值，
# 否则预裁比例会按 0.53 裁、而槽位实际是 0.58，图会被压扁。
PX_COVER_HERO = (266, 459)

# 原版封面主视觉尺寸，仅作记录与对照
PX_COVER_HERO_ORIGINAL = (266, 502)


def _ratio(px: tuple[int, int]) -> float:
    return round(px[0] / px[1], 4)


@dataclass(frozen=True)
class Slot:
    """一个图片槽位。

    id         稳定标识：content.json 的 images 键、界面上的槽名、输出文件名
    page       1-based 页码（1=封面 2=品牌大事件 3=发展历程 4+=产品页）
    role       这个槽内容上要什么 —— 给 AI 选图、给你看占位文字
    ratio      目标宽高比。`crop=True` 时是预裁比例；`crop=False` 时只是参考框
    fit        模板里用 cover 还是 contain
    crop       是否按 ratio 预裁。logo 不裁（裁 logo 是错的）
    required   缺了是否算"成品不完整"（可选槽缺了不显示，也不报缺）
    label      占位图上显示的短文字
    selector   定位这个槽**容器**的 CSS 选择器（相对所在 .slide）
    """

    id: str
    page: int
    role: str
    ratio: float
    fit: Fit = "cover"
    crop: bool = True
    required: bool = True
    label: str = ""
    selector: str = ""
    meta: dict = field(default_factory=dict)

    @property
    def target_px(self) -> tuple[int, int]:
        return self.meta.get("px", (0, 0))


# 与品牌无关的固定槽位（第 1-3 页）
_FIXED: tuple[Slot, ...] = (
    Slot(
        id="cover_logo",
        page=1,
        role="品牌 logo：横版、透明底 PNG。必须真图，绝不允许生成。不预裁。",
        ratio=_ratio(PX_COVER_LOGO_BAR),
        fit="contain",
        crop=False,
        label="品牌 LOGO",
        selector=".cover-brand-bar",
        meta={"px": PX_COVER_LOGO_BAR},
    ),
    Slot(
        id="cover_hero_1",
        page=1,
        role="极竖构图人像（代言人 / 合作艺人 / 品牌形象大片人物）。官网通常没有，走图片搜索。",
        ratio=_ratio(PX_COVER_HERO),
        label="代言人 1",
        selector=".cover-image-box:nth-child(1)",
        meta={"px": PX_COVER_HERO},
    ),
    Slot(
        id="cover_hero_2",
        page=1,
        role="同 cover_hero_1，第二张极竖人像。",
        ratio=_ratio(PX_COVER_HERO),
        label="代言人 2",
        selector=".cover-image-box:nth-child(2)",
        meta={"px": PX_COVER_HERO},
    ),
    Slot(
        id="story_hero",
        page=2,
        role="品牌官方主视觉：人物或产品场景，接近正方形。来自官网品牌故事页或首页轮播。",
        ratio=_ratio(PX_STORY_HERO),
        label="品牌主视觉",
        selector=".story-image-section .box-4-3",
        meta={"px": PX_STORY_HERO},
    ),
    Slot(
        id="timeline_1",
        page=3,
        role="与时间轴某一年对应的活动现场照（发布会 / 签约 / 获奖）。可选：没有就整槽不显示，不留占位。",
        ratio=_ratio(PX_TIMELINE),
        required=False,
        label="品牌活动",
        selector=".h-img-wrapper",
        meta={"px": PX_TIMELINE},
    ),
)

_PRODUCT_ROLE = "单个产品图，必须与同格的产品名一一对应。来自官网产品系列页。"


def build_slots(product_pages: int = 3) -> list[Slot]:
    """按产品页数生成完整槽位表。产品页 1-3 页，每页 4 个产品槽。"""
    if not 1 <= product_pages <= 3:
        raise ValueError(f"product_pages 须在 1..3，得到 {product_pages}")

    slots: list[Slot] = list(_FIXED)
    for idx in range(product_pages * 4):
        n = idx + 1
        pos = idx % 4 + 1
        slots.append(
            Slot(
                id=f"product_{n:02d}",
                page=4 + idx // 4,
                role=_PRODUCT_ROLE,
                ratio=_ratio(PX_PRODUCT),
                label=f"产品 {n}",
                selector=f".product-card:nth-child({pos}) .box-4-3",
                meta={"px": PX_PRODUCT, "position": pos, "product_page": idx // 4 + 1},
            )
        )
    return slots


def slot_map(product_pages: int = 3) -> dict[str, Slot]:
    return {s.id: s for s in build_slots(product_pages)}


def slots_for_content(content: dict) -> list[Slot]:
    """从**实际内容**反推槽位表。

    与 build_slots 的区别：build_slots 是"满配 3 页共 17 槽"的规范表，供 AI 层
    知道该填几个槽；而这个按内容里真实存在的产品项生成槽位——某页只有 2 个产品时，
    就不该有第 3、4 个槽，否则回归会把"本来就不该渲染的格子"报成缺图。

    槽位 id 沿用 item 里带的 slot（如 product_01），位置由它在页内的次序决定，
    这样 id 稳定、选择器跟着版式走。
    """
    slots: list[Slot] = list(_FIXED)
    pages = ((content.get("products") or {}).get("pages")) or []
    counter = 0
    for pi, page in enumerate(pages):
        for pos, item in enumerate(page.get("items") or [], start=1):
            counter += 1
            slots.append(
                Slot(
                    id=item.get("slot") or f"product_{counter:02d}",
                    page=4 + pi,
                    role=_PRODUCT_ROLE,
                    ratio=_ratio(PX_PRODUCT),
                    label=f"产品 {counter}",
                    selector=f".product-card:nth-child({pos}) .box-4-3",
                    meta={"px": PX_PRODUCT, "position": pos, "product_page": pi + 1},
                )
            )
    return slots


def pages_in_content(content: dict) -> int:
    return len(((content.get("products") or {}).get("pages")) or [])


def product_slots(product_pages: int = 3) -> list[Slot]:
    return [s for s in build_slots(product_pages) if s.id.startswith("product_")]


def required_slots(product_pages: int = 3) -> list[Slot]:
    return [s for s in build_slots(product_pages) if s.required]


def total_pages(product_pages: int = 3) -> int:
    """封面 + 品牌大事件 + 发展历程 + 产品页"""
    return 3 + product_pages
