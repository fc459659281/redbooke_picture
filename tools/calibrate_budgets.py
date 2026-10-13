"""标定文案字数预算。

不是拍脑袋定"正文 120-160 字"，而是真的排一遍版，量出每种长度还剩多少余量，
再倒推出安全的预算。版式一改就得重标一次。

    python tools/calibrate_budgets.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from brandkit.config import load_config  # noqa: E402
from brandkit.pipeline import run_card  # noqa: E402
from brandkit.render.shot import open_card, measure_text_fit  # noqa: E402
from brandkit.slots import build_slots  # noqa: E402

FILLER = "谷雨以光甘草定为核心成分，专注为国人肤质研发护肤产品，自建研发中心持续深耕。"


def make_text(chars: int) -> str:
    """生成恰好约 chars 个字的测试文字（中文按字算）。"""
    out = ""
    while len(out) < chars:
        out += FILLER
    return out[:chars]


def base_content(story_chars: int, desc_chars: int, name_chars: int) -> dict:
    return {
        "brand": {"name": "标定牌", "cover_title": "每天认识一个品牌", "cover_label": "国货之光"},
        "story": {"heading": "品牌大事件", "text": make_text(story_chars)},
        "timeline": {
            "heading": "发展历程",
            "nodes": [
                {"year": "2016年", "title": "品牌创立", "desc": make_text(desc_chars), "image": None},
                {"year": "2019年", "title": "快速增长", "desc": make_text(desc_chars), "image": None},
                {"year": "2023年", "title": "声量爆发", "desc": make_text(desc_chars), "image": None},
                {"year": "2025年", "title": "品牌升级", "desc": make_text(desc_chars), "image": None},
            ],
        },
        "products": {"pages": [
            {"heading": "美白系列", "items": [
                {"name": make_text(name_chars), "slot": f"product_{i:02d}"} for i in range(1, 5)
            ]},
            {"heading": "抗老系列", "items": [
                {"name": make_text(name_chars), "slot": f"product_{i:02d}"} for i in range(5, 9)
            ]},
            {"heading": "修护系列", "items": [
                {"name": make_text(name_chars), "slot": f"product_{i:02d}"} for i in range(9, 13)
            ]},
        ]},
        "meta": {"account_name": "品牌收藏夹", "colors": {"theme": "#1F3A5F", "accent": "#5B8DB8"}},
    }


# 每个字段试几个长度，看哪一档开始没有余量
GRID = {
    "story.text": [100, 140, 180, 220, 260],
    "timeline desc": [50, 70, 90, 110],
    "product name": [8, 12, 16, 20],
}


def main() -> int:
    cfg = load_config()
    slots = build_slots(3)
    print("=" * 76)
    print("标定：不同字数下的页面余量（余量 < 20px 视为危险）")
    print("=" * 76)

    findings: dict[str, int] = {}

    for label, lengths in GRID.items():
        print(f"\n【{label}】")
        for n in lengths:
            content = base_content(
                story_chars=n if label == "story.text" else 140,
                desc_chars=n if label == "timeline desc" else 70,
                name_chars=n if label == "product name" else 12,
            )
            run_dir = cfg.runs_dir / "_calibrate"
            report = run_card(cfg, run_dir, content)
            with open_card(Path(report["card_html"]), cfg) as page:
                fit = measure_text_fit(page)
            # 只看受影响的页：正文=2 时间轴=3 产品=4
            page_no = {"story.text": 2, "timeline desc": 3, "product name": 4}[label]
            entry = next(f for f in fit if f["slide"] == page_no)
            bad = entry["clipped"] or entry["truncated"]
            verdict = "危险" if (entry["headroom_px"] < 20 or bad) else "安全"
            extra = ""
            if entry["clipped"]:
                extra = f" 裁切={entry['clipped']}"
            if entry["truncated"]:
                extra = f" 省略号={[t['where'] for t in entry['truncated']]}"
            print(f"  {n:>4} 字 -> 第{page_no}页余 {entry['headroom_px']:>4}px  {verdict}{extra}")
            if verdict == "安全":
                findings[label] = n

    print("\n" + "=" * 76)
    print("建议预算（安全范围内的最大值）：")
    for k, v in findings.items():
        print(f"  {k}: <= {v}")
    print("\n把结论写回 config.yaml 的 copy_budget，再删掉 runs/_calibrate。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
