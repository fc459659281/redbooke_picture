"""自检：不依赖网络和 AI 的断言集合。

    python tools/selftest.py

覆盖三块容易悄悄坏掉的地方：颜色派生公式、产品分页规则、弹性版式与占位。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from brandkit import colors, layout  # noqa: E402
from brandkit.config import load_config  # noqa: E402
from brandkit.pipeline import (  # noqa: E402
    apply_patch,
    load_content,
    run_artifacts,
    run_card,
    safe_name,
    set_path,
    split_run_name,
)
from brandkit.slots import build_slots, total_pages  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + detail) if detail else ''}")
    if not cond:
        FAILS.append(name)


def test_colors() -> None:
    print("\n[颜色派生]")
    colors.selftest()
    v = colors.theme_vars("#000000", "#000000")
    check("纯黑主题不崩", v["--tint"].startswith("#") and v["--accent-hover"] != "#000000",
          f"tint={v['--tint']} hover={v['--accent-hover']}")
    check("半透明叠色带正确 alpha", v["--theme-a15"].endswith("0.15)"), v["--theme-a15"])


def test_layout() -> None:
    print("\n[产品分页]")
    expect = {
        0: [], 1: [1], 2: [2], 3: [3], 4: [4],
        5: [3, 2], 6: [4, 2], 7: [4, 3], 8: [4, 4],
        9: [4, 3, 2], 10: [4, 4, 2], 11: [4, 4, 3], 12: [4, 4, 4],
        13: [4, 4, 4],  # 超出上限截断
    }
    for n, want in expect.items():
        got = layout.distribute(n)
        check(f"{n} 个产品 -> {want}", got == want, f"实得 {got}")

    for n in range(1, 13):
        sizes = layout.distribute(n)
        check(f"{n}: 每页 1-4 个、总和不丢", all(1 <= s <= 4 for s in sizes) and sum(sizes) == n,
              str(sizes))
        if n >= 5:
            # 只有 1 个产品的品牌（n=1）无法避免单一格，但 5 个以上不许出现
            check(f"{n}: 不出现只有 1 个产品的页", all(s != 1 for s in sizes), str(sizes))

    check("超出 12 个会被报告", len(layout.dropped_items(list(range(15)))) == 3)

    kept, dropped = layout.timeline_nodes(list(range(6)))
    check("6 个时间轴节点 -> 保首尾 4 个", len(kept) == 4 and kept[0] == 0 and kept[-1] == 5,
          f"kept={kept} dropped={dropped}")


def test_elastic_render() -> None:
    """弹性版式 + 缺图占位：3 个时间轴节点、1 页产品、只给一半图片。"""
    print("\n[弹性版式与占位]")
    cfg = load_config()

    content = {
        "brand": {"name": "测试牌", "cover_title": "每天认识一个品牌", "cover_label": "新锐黑马"},
        "story": {"heading": "品牌大事件", "text": "一句话介绍。" * 12},
        "timeline": {
            "heading": "发展历程",
            "nodes": [
                {"year": "2020年", "title": "创立", "desc": "在杭州创立。" * 6, "image": None},
                {"year": "2022年", "title": "扩张", "desc": "进入线下。" * 6, "image": None},
                {"year": "2024年", "title": "出海", "desc": "进入东南亚。" * 6, "image": None},
            ],
        },
        "products": {
            "pages": [
                {
                    "heading": "洁面系列",
                    "items": [
                        {"name": "氨基酸洁面", "slot": "product_01"},
                        {"name": "控油洗面奶", "slot": "product_02"},
                    ],
                }
            ]
        },
        "meta": {"account_name": "品牌收藏夹", "colors": {"theme": "#1F3A5F", "accent": "#5B8DB8"}},
    }

    # 只给 logo 和第一个产品图，其余走占位
    sources = {
        "cover_logo": ROOT / "fixtures" / "sources" / "guyu" / "cover_logo.png",
        "product_01": ROOT / "fixtures" / "sources" / "guyu" / "product_01.jpg",
    }
    run_dir = cfg.path("runs", "_selftest")
    if run_dir.exists():
        import shutil

        shutil.rmtree(run_dir, ignore_errors=True)
    report = run_card(cfg, run_dir, content, slot_sources=sources)

    check("页数 = 3 + 1 产品页", report["slides"] == total_pages(1) == 4, f"实得 {report['slides']}")

    # 产品页只有 2 个槽
    product_slots = [s for s in build_slots(1) if s.id.startswith("product_")]
    check("1 页产品 -> 4 个产品槽位定义", len(product_slots) == 4, f"实得 {len(product_slots)}")

    log = {e["slot"]: e for e in report["image_log"]}
    check("logo 走原图（不裁切）", log.get("cover_logo", {}).get("cropped") is False)
    check("产品图走了预裁", log.get("product_01", {}).get("cropped") is True)

    # 只有 2 个产品，第 3、4 格不该出现在 DOM 里
    from brandkit.render.shot import open_card  # 延迟导入，避免无谓的 Playwright 启动
    with open_card(Path(report["card_html"]), cfg) as page:
        placeholders = page.evaluate("document.querySelectorAll('.img-placeholder').length")
        cards = page.evaluate("document.querySelectorAll('.product-card').length")
        name_lines = page.evaluate("document.querySelectorAll('.cover-brand-name').length")

    check("缺的产品格没渲染出多余卡片", cards == 2, f"实得 {cards}")
    check("缺图渲染成占位块", placeholders >= 4, f"实得 {placeholders}")
    check("品牌名行容器恒定存在（保证主视觉高度稳定）", name_lines == 1, f"实得 {name_lines}")

    # 有图可放的槽位必须全部命中；没给图的槽（如可选的时间轴图）不追求命中
    unfound = [s for s in report["images"] if not report["slots"].get(s, {}).get("found")]
    check("凡是放了图的槽位都能定位到", not unfound, str(unfound))

    # 产品格高度不能被内容量改变——否则预裁比例会与实际渲染对不上
    p1 = report["slots"].get("product_01", {})
    check("2 个产品的页里，产品格仍是 255x293",
          (p1.get("w"), p1.get("h")) == (255, 293), f"实得 {p1.get('w')}x{p1.get('h')}")

    h = {s: report["slots"][s]["h"] for s in ("story_hero", "product_01") if report["slots"].get(s, {}).get("found")}
    check("缺图页的槽位尺寸依然可测", h.get("story_hero", 0) == 490, str(h))

    print(f"  产出 {run_dir}（临时目录，跑完清理）")


def test_junk_filter() -> None:
    """素材过滤。

    重点盯一个曾经踩过的坑：ASCII 关键词用子串匹配时，百度图片 URL 里的
    `&app=138` 会命中 "app"，导致**所有**搜索候选被打成"疑似二维码"、
    整体扣 3 分——图片搜索功能静默失效，报错信息里还看不出原因。
    """
    print("\n[素材过滤]")
    from brandkit.assign import is_junk

    cases = [
        ({"alt": "谷雨 品牌代言人", "src": "https://img0.baidu.com/it/u=1,2&fm=253&app=138"}, False),
        ({"alt": "谷雨 全球代言人", "src": "https://img2.baidu.com/it/u=9&app=120"}, False),
        ({"alt": "谷雨品牌Logo", "src": "https://www.guyu.com.cn/upload/images/site/x.png"}, False),
        ({"alt": "官方微博", "src": "https://x.com/a.jpg"}, True),
        ({"alt": "", "src": "https://x.com/static/icon_wechat.svg"}, True),
        ({"alt": "", "src": "https://x.com/img/qrcode.png"}, True),
        ({"alt": "招聘", "src": "https://x.com/a.jpg"}, True),
        ({"alt": "", "src": "https://x.com/img/loading.gif"}, True),
    ]
    for entry, want in cases:
        got = is_junk(entry)
        check(f"junk({entry.get('alt') or entry['src'][-18:]!r}) == {want}", got == want,
              f"实得 {got}")


def test_json_extraction() -> None:
    """模型输出的 JSON 容错。同样盯一个踩过的坑：截断时不能"将就解析"。"""
    print("\n[模型输出解析]")
    from brandkit.ai import AIError
    from brandkit.ai.client import extract_json

    check("纯 JSON", extract_json('{"a":1}') == {"a": 1})
    check("```json 围栏", extract_json('```json\n{"a":1}\n```') == {"a": 1})
    check("夹在说明文字里", extract_json('好的：\n{"a":1}\n以上') == {"a": 1})
    check("字符串里的括号不误配", extract_json('{"s":"}"}')["s"] == "}")
    check("嵌套", extract_json('{"a":{"b":[1,2]}}')["a"]["b"] == [1, 2])

    # 截断的响应当报错，绝不能返回里面那个完整的内层数组
    truncated = '{"brand":{"name":"谷雨"},"story":{"sources":[0,2,3]}, "timeline":{'
    try:
        got = extract_json(truncated)
    except AIError as exc:
        check("截断时明确报错而不是将就", "截断" in str(exc) or "JSON" in str(exc), str(exc)[:40])
    else:
        check("截断时明确报错而不是将就", False, f"却返回了 {got!r}")


def test_run_name_split() -> None:
    print("\n[任务名解析]")
    # 目录名是任务的唯一标识，而品牌名自己可能带下划线，所以从右边切两刀。
    for brand in ("谷雨", "韩束（KanS）", "谷雨_复现", "a_b", "品牌 名", "YSL·圣罗兰"):
        name = f"{safe_name(brand)}_20261013_222633"
        got_brand, stamp = split_run_name(name)
        check(f"品牌往返：{brand}",
              got_brand == safe_name(brand) and stamp == "20261013_222633",
              f"→ {got_brand!r} / {stamp!r}")
    check("不合规的名字回落", split_run_name("foo") == ("foo", ""), str(split_run_name("foo")))
    check("时间戳形状不对也回落", split_run_name("品牌_2026_222633") == ("品牌_2026_222633", ""),
          str(split_run_name("品牌_2026_222633")))

    empty = run_artifacts(ROOT / "runs" / "_no_such_run_dir")
    check("空目录：has 全 False、updated_at 为 None",
          not any(empty["has"].values()) and empty["updated_at"] is None)


def test_content_patch() -> None:
    print("\n[补丁写入]")
    # 这条是自动暂存的安全论证：一份补丁里混进坏路径时，好路径必须照样落地。
    # 原来 list 越界会抛 IndexError → 500，而文件写在整批路径走完之后，
    # 于是整份补丁连同已经应用的文字编辑一起丢。
    content = {
        "story": {"text": "原文"},
        "timeline": {"nodes": [{"year": "2003年"}, {"year": "2004年"}]},
        "meta": {"account_name": "品牌收藏夹"},  # 没有 page_numbers：页码是渲染时合成的
    }
    r = apply_patch(content, texts={
        "story.text": "改过的正文",
        "timeline.nodes.9.year": "越界",     # 越界下标 → skipped
        "meta.page_numbers.0": "2",          # 中间键缺失 → skipped
    })
    check("好路径照样落地", content["story"]["text"] == "改过的正文", content["story"]["text"])
    check("坏的记 skipped 而不是抛",
          sorted(r["skipped"]) == ["meta.page_numbers.0", "timeline.nodes.9.year"],
          str(r["skipped"]))
    check("applied 只数成功的", r["applied"] == 1, str(r["applied"]))

    for path in ("timeline.nodes.x.year", "scalar.deep", "nul.x", "story.text"):
        check(f"坏路径返回 False 不抛：{path}",
              set_path({"timeline": {"nodes": []}, "scalar": 1, "nul": None}, path, "v") is False)

    merged = {"story": {}}
    r2 = apply_patch(merged, images={"cover_logo": "images/pool/logo.png"})
    check("images 直接并进 content.images",
          merged["images"]["cover_logo"].endswith("logo.png") and r2["applied"] == 1)


def main() -> int:
    print("=" * 60)
    print("自检")
    print("=" * 60)
    test_colors()
    test_layout()
    test_junk_filter()
    test_json_extraction()
    test_run_name_split()
    test_content_patch()
    try:
        test_elastic_render()
    finally:
        # 自检不该在 runs/ 里留垃圾
        import shutil

        shutil.rmtree(load_config().path("runs", "_selftest"), ignore_errors=True)
    print()
    print("=" * 60)
    if FAILS:
        print(f"未通过 {len(FAILS)} 项: {FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
