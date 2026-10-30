"""品牌方素材 run 的交付前检查。

    python tools/check_brand_material_run.py runs/<品牌>_<时间戳>

理由：德玛纳那套四季素材暴露了三类"图看着没问题、成品却不对"的错误——
产品人像被按槽位比例裁掉头顶、没有官方品名却硬填标签、封面主标题被品牌 slogan 顶掉。
这些都能在读产物时静态查出来，不必等出图后靠人眼发现。

检查项：
  1. 封面主标题必须是「每天认识一个品牌」（品牌 slogan 放 cover_label）
  2. 产品槽的源图若不在 image_framing.contain，按 255:293 预裁会丢失 >5% 的一条边 → 人像可能被截断
  3. 有没有单品名的产品页，card.html 必须使用 no-labels 布局
  4. 没有 cover_logo 时必须开 show_name_line；cover_logo 不能是全透明图
  5. report.json 不能有缺图 / 文字溢出，页数要和 content 的产品页数一致
  6. 卡面 / 发布文案的合规命中只提示，不判失败（需人工判断）

退出码：0 通过，1 有问题，2 用法/产物缺失。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from brandkit.imageops.quality import top_edge  # noqa: E402
from brandkit.slots import PX_PRODUCT  # noqa: E402

FIXED_COVER_TITLE = "每天认识一个品牌"
PRODUCT_RATIO = PX_PRODUCT[0] / PX_PRODUCT[1]


def _read(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def _local_path(value: str | None) -> Path | None:
    if not value:
        return None
    p = Path(value)
    return p if p.is_absolute() else (Path.cwd() / p)


def _crop_loss(w: int, h: int, ratio: float) -> float:
    current = w / h
    return max(0.0, 1 - min(ratio / current, current / ratio))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print(__doc__)
        return 2
    run_dir = Path(args[0])
    plan = _read(run_dir / "plan.json")
    content = _read(run_dir / "content.json")
    report = _read(run_dir / "report.json")
    if not plan or not content:
        print(f"缺少 plan.json / content.json：{run_dir}")
        return 2

    problems: list[str] = []
    notes: list[str] = []

    # 1. 封面主标题
    title = (content.get("brand") or {}).get("cover_title")
    if title != FIXED_COVER_TITLE:
        problems.append(
            f"封面主标题是「{title}」，这个账号固定用「{FIXED_COVER_TITLE}」；"
            "品牌 slogan 应放 cover_label"
        )

    # 2. 产品图裁切
    contain = set((plan.get("image_framing") or {}).get("contain") or [])
    for sid, entry in sorted((plan.get("images") or {}).items()):
        if not sid.startswith("product_"):
            continue
        p = _local_path((entry or {}).get("local"))
        if not p:
            continue
        if not p.exists():
            problems.append(f"{sid}: 源图不存在 {p}")
            continue
        try:
            with Image.open(p) as im:
                w, h = im.size
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{sid}: 源图读不出来（{exc}）")
            continue
        loss = _crop_loss(w, h, PRODUCT_RATIO)
        if sid not in contain and loss >= 0.05:
            problems.append(
                f"{sid}: 不在 image_framing.contain，按 255:293 预裁会裁掉原图约 "
                f"{loss * 100:.0f}% 的尺寸（居中裁切，每边约 {loss * 50:.0f}%），"
                "人物可能被截断"
            )

    # 3. 无品名页的版式
    pages = ((content.get("products") or {}).get("pages")) or []
    unnamed = any(
        not any((it.get("name") or "").strip() for it in (p.get("items") or []))
        for p in pages
    )
    card = run_dir / "card.html"
    if unnamed:
        if card.exists():
            if "no-labels" not in card.read_text(encoding="utf-8"):
                problems.append("有没有单品名的产品页，但 card.html 里没有 no-labels 布局")
        else:
            notes.append("card.html 还没生成，无法核对无标签布局")

    # 4. 封面 logo / 品牌名行
    logo = (plan.get("images") or {}).get("cover_logo") or {}
    logo_path = _local_path(logo.get("local"))
    show_name = bool((content.get("brand") or {}).get("show_name_line"))
    if not logo_path:
        if not show_name:
            problems.append("没有 cover_logo 且 show_name_line 没开：封面会没有品牌名")
    elif logo_path.exists():
        try:
            with Image.open(logo_path) as im:
                if im.mode in ("RGBA", "LA") and im.getchannel("A").getextrema()[1] == 0:
                    problems.append("cover_logo 是全透明图：成品封面的 logo 位会是空白")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"cover_logo 读不出来（{exc}）")
    else:
        problems.append(f"cover_logo 源图不存在：{logo_path}")

    # 4b. 封面代言人：高清、无字
    for sid in ("cover_hero_1", "cover_hero_2"):
        entry = (plan.get("images") or {}).get(sid) or {}
        p = _local_path(entry.get("local"))
        if not p:
            problems.append(f"{sid}: 没有封面代言人图（成品会是占位）")
            continue
        if not p.exists():
            problems.append(f"{sid}: 源图不存在 {p}")
            continue
        try:
            with Image.open(p) as im:
                w, h = im.size
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{sid}: 源图读不出来（{exc}）")
            continue
        if min(w, h) < 900 or max(w, h) < 1400:
            problems.append(
                f"{sid}: 源图 {w}x{h} 偏小；封面代言人建议短边 ≥900、长边 ≥1400"
            )
        edge = top_edge(p)
        if edge is not None and edge > 22:
            notes.append(
                f"{sid}: 顶部边缘密度 {edge:.0f}，可能有文字或复杂背景；请确认是无字写真"
            )

    # 5. 渲染报告
    if not report:
        problems.append("还没有 report.json，先渲染一次")
    else:
        if report.get("missing"):
            problems.append(f"缺图：{', '.join(report['missing'])}")
        if report.get("overflow"):
            problems.append(f"文字溢出：{report['overflow']}")
        if pages and report.get("slides") != 3 + len(pages):
            problems.append(
                f"页数不一致：content 有 {len(pages)} 个产品/特色页，"
                f"实际截图 {report.get('slides')} 页"
            )
        for w in report.get("crop_warnings") or []:
            notes.append(w.get("message") or str(w))

    # 6. 合规只提示
    comp = _read(run_dir / "compliance.json") or {}
    if comp.get("total"):
        notes.append(f"卡面合规命中 {comp['total']} 处，需人工判断")
    copy_comp = ((_read(run_dir / "copy_pack.json") or {}).get("compliance") or {})
    if copy_comp.get("total"):
        notes.append(f"发布文案合规命中 {copy_comp['total']} 处，需人工判断")

    print(f"检查: {run_dir}")
    print(f"  页数: {len(pages) + 3}（3 固定页 + {len(pages)} 产品/特色页）")
    for n in notes:
        print(f"  注意: {n}")
    for p in problems:
        print(f"  问题: {p}")
    if problems:
        print(f"未通过：{len(problems)} 个问题")
        return 1
    print("通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
