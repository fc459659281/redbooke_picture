"""验收测试：能否复现谷雨。

用现成谷雨数据喂引擎，与手工那份成品逐项比对。这是 Phase 1 的验收基准，
也是以后每次改模板的回归测试。

    python tools/verify_reproduction.py           # 用缓存基准
    python tools/verify_reproduction.py --rebase  # 重新量原版基准
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from brandkit import regression as R  # noqa: E402
from brandkit.config import load_config  # noqa: E402
from brandkit.pipeline import new_run_dir, run_card, load_content  # noqa: E402
from brandkit.render.shot import diagnose_overflow, measure_overflow, open_card  # noqa: E402
from brandkit.slots import build_slots  # noqa: E402

ORIGINAL = ROOT / "小红书商业模板-谷雨品牌.html"
CONTENT = ROOT / "fixtures" / "谷雨.content.json"
IMAGES = ROOT / "fixtures" / "谷雨.images.json"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebase", action="store_true", help="重新量原版基准")
    ap.add_argument("--diagnose", action="store_true", help="打印超出页底的具体元素")
    args = ap.parse_args()

    cfg = load_config()
    print("=" * 70)
    print("1. 基准：用同一套代码量原版成品")
    print("=" * 70)
    if args.rebase or not (cfg.baseline_dir / "guyu.json").exists():
        baseline = R.save_baseline(cfg, ORIGINAL, 3, "guyu")
    else:
        baseline = R.load_baseline(cfg, "guyu")
        print(f"沿用已存基准，{len(baseline['slots'])} 个槽位，"
              f"{len(baseline['overflow'])} 处溢出")

    print()
    print("=" * 70)
    print("2. 生成：用谷雨数据跑完整引擎")
    print("=" * 70)
    content = load_content(CONTENT)
    images = load_content(IMAGES)
    run_dir = new_run_dir(cfg, content["brand"]["name"] + "_复现")
    report = run_card(cfg, run_dir, content, slot_sources=images)
    print(f"  卡片 {report['card_html']}")
    print(f"  {report['slides']} 页，槽位命中 "
          f"{len(report['slots']) - len(report['missing'])}/{len(report['slots'])}")

    print()
    print("=" * 70)
    print("3. 比对")
    print("=" * 70)
    res = R.compare(baseline, report)
    print(R.report_text(res))

    if args.diagnose:
        for label, html in (("原版", ORIGINAL), ("生成", Path(report["card_html"]))):
            with open_card(html, cfg) as page:
                bad = [o for o in measure_overflow(page) if o.get("where") == "整页"]
                ids = [o["slide"] for o in bad]
                print(f"\n  [{label}] 整页溢出的页: {ids}")
                for idx in ids:
                    print(f"    第 {idx} 页超出页底的元素：")
                    for d in diagnose_overflow(page, idx - 1):
                        print(f"      {d['tag']}.{d['cls'][:28]:<28} "
                              f"rect={d['rect']} over_y={d['over_y']} over_x={d['over_x']}")

    ok = not res["size_diffs"] and not res["new_overflow"]
    print()
    print("=" * 70)
    print("验收结果:", "通过" if ok else "未通过")
    print("=" * 70)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
