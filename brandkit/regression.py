"""回归：拿原版成品当基准，比对生成器的输出。

"复现谷雨"是验收基准，所以基准本身也要用**同一套测量代码**量出来——
拿眼睛对着两张图比，比不出 2px 的差异，也分不清哪个是原有问题、哪个是新引入的。

刻意区分两类槽位：
  * 严格槽位：版式未改动的页（第 2 页起），尺寸必须与基准一致
  * 已变更槽位：封面。v2 在 logo 条下加了一行品牌名，主视觉高度因此变小——
    这是**有意的**几何变更，只记录 v2 自身的值，不与基准比对
"""

from __future__ import annotations

import json
from pathlib import Path

from .config import Config
from .render.shot import measure_overflow, measure_slots, measure_text_fit, open_card
from .slots import Slot, build_slots

# 封面有意改版，不参与与原版的严格比对
COVER_SLOTS = {"cover_logo", "cover_hero_1", "cover_hero_2"}

TOLERANCE_PX = 2


def measure_html(cfg: Config, html_path: str | Path, product_pages: int = 3) -> dict:
    """量任意一份卡片 HTML 的槽位尺寸与溢出。"""
    slots = build_slots(product_pages)
    with open_card(html_path, cfg) as page:
        rects = measure_slots(page, slots)
        overflow = measure_overflow(page)
        text_fit = measure_text_fit(page)
        slides = page.evaluate("document.querySelectorAll('.slide').length")
    return {
        "html": str(html_path),
        "slides": slides,
        "slots": {
            sid: {"w": r.get("w"), "h": r.get("h"), "found": r.get("found")}
            for sid, r in rects.items()
        },
        "overflow": overflow,
        "text_fit": text_fit,
    }


def save_baseline(cfg: Config, html_path: str | Path, product_pages: int = 3, name: str = "guyu") -> dict:
    """量一份基准 HTML 并存盘。返回量到的数据（方便调用方直接用）。"""
    data = measure_html(cfg, html_path, product_pages)
    cfg.baseline_dir.mkdir(parents=True, exist_ok=True)
    out = cfg.baseline_dir / f"{name}.json"
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"基准已保存: {out}")
    print(f"  页数 {data['slides']}，槽位 {len(data['slots'])}，溢出 {len(data['overflow'])} 处")
    return data


def load_baseline(cfg: Config, name: str = "guyu") -> dict:
    path = cfg.baseline_dir / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"没有基准文件 {path}，先跑 save_baseline()")
    return json.loads(path.read_text(encoding="utf-8"))


def compare(
    baseline: dict,
    report: dict,
    *,
    strict_slots: set[str] | None = None,
    tolerance: int = TOLERANCE_PX,
) -> dict:
    """比对。返回 {"size_diffs": [...], "new_overflow": [...], "fixed_overflow": [...]}"""
    strict = strict_slots if strict_slots is not None else None

    size_diffs = []
    for sid, base in baseline["slots"].items():
        if strict is not None and sid not in strict:
            continue
        if sid in COVER_SLOTS:
            continue  # 封面有意改版
        got = report["slots"].get(sid)
        if not got or not got.get("found"):
            size_diffs.append({"slot": sid, "problem": "生成结果里找不到这个槽"})
            continue
        if not base.get("found"):
            continue
        dw = abs((got.get("w") or 0) - (base.get("w") or 0))
        dh = abs((got.get("h") or 0) - (base.get("h") or 0))
        if dw > tolerance or dh > tolerance:
            size_diffs.append(
                {
                    "slot": sid,
                    "baseline": f"{base['w']}x{base['h']}",
                    "generated": f"{got['w']}x{got['h']}",
                    "delta": f"{dw}x{dh}",
                }
            )

    def key(o):
        return (o["slide"], o["where"], o["axis"])

    base_of = {key(o): o["over"] for o in baseline["overflow"]}
    new_of = {key(o): o["over"] for o in report["overflow"]}

    new_overflow = [{"slide": k[0], "where": k[1], "axis": k[2], "over": v}
                    for k, v in new_of.items() if k not in base_of]
    worse = [{"slide": k[0], "where": k[1], "axis": k[2], "was": base_of[k], "now": v}
             for k, v in new_of.items() if k in base_of and v > base_of[k] + tolerance]
    fixed = [{"slide": k[0], "where": k[1]} for k in base_of if k not in new_of]

    return {
        "size_diffs": size_diffs,
        "new_overflow": new_overflow + worse,
        "fixed_overflow": fixed,
        "headroom": report.get("text_fit") or [],
        "pre_existing_overflow": [{"slide": k[0], "where": k[1], "axis": k[2], "over": v}
                                  for k, v in base_of.items()],
    }


def report_text(result: dict) -> str:
    lines = []
    if result["size_diffs"]:
        lines.append(f"槽位尺寸不符 {len(result['size_diffs'])} 处:")
        for d in result["size_diffs"]:
            lines.append(f"  - {d}")
    else:
        lines.append("槽位尺寸: 全部符合基准")

    if result["new_overflow"]:
        lines.append(f"新引入的文字裁切/截断 {len(result['new_overflow'])} 处:")
        for d in result["new_overflow"]:
            lines.append(f"  - {d}")
    else:
        lines.append("文字裁切: 没有新引入的")

    if result.get("headroom"):
        tight = [h for h in result["headroom"] if h["headroom_px"] < 20]
        desc = ", ".join(f"第{h['slide']}页余 {h['headroom_px']}px" for h in result["headroom"])
        lines.append(f"文字余量: {desc}")
        if tight:
            lines.append(f"  ! 有 {len(tight)} 页余量不足 20px，再加字就会被裁")

    if result["fixed_overflow"]:
        lines.append(f"原有裁切已消失 {len(result['fixed_overflow'])} 处: {result['fixed_overflow']}")
    if result["pre_existing_overflow"]:
        lines.append(f"（原版本身就有的文字裁切 {len(result['pre_existing_overflow'])} 处，不计入新问题）")
    return "\n".join(lines)
