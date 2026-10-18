"""自检：不依赖网络和 AI 的断言集合。

    python tools/selftest.py

覆盖三块容易悄悄坏掉的地方：颜色派生公式、产品分页规则、弹性版式与占位。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from brandkit import colors, layout  # noqa: E402
from brandkit.assign import build_product_pages, image_key, is_junk_name  # noqa: E402
from brandkit.config import load_config  # noqa: E402
from brandkit.pipeline import (  # noqa: E402
    apply_patch,
    load_content,
    rel_for_web,
    run_artifacts,
    run_card,
    safe_name,
    set_path,
    split_run_name,
)
from brandkit.scraper.site import classify_nav, find_series_pages  # noqa: E402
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


def test_name_junk() -> None:
    print("\n[产品名垃圾过滤]")
    # 项目里原本没有针对"名字"的过滤，于是韩束官网每张产品图的 alt="main"
    # 一路走进成品的标题栏。
    for bad in ("main", "MAIN", "  about ", "image", "banner", "wechat", "图片", "123", "", "   "):
        check(f"判为占位名：{bad!r}", is_junk_name(bad) is True)
    for good in ("377淡斑精华液", "X肽面霜", "光甘草定美白精华露", "KanS 377", "A"):
        check(f"判为真名：{good!r}", is_junk_name(good) is False)


def test_series_discovery() -> None:
    print("\n[系列页发现]")
    # 韩束的形状：系列页只差在 query 上（/list_14/?md=14），而旧写法把 pattern
    # 锚定在完整 URL 上，一个都匹配不上，产品页全丢。
    kans = [
        {"href": "https://kans.cn/list_27/?md=27", "text": "蓝铜肽系列", "same_site": True},
        {"href": "https://kans.cn/list_14/?md=14", "text": "377美白系列", "same_site": True},
        {"href": "https://kans.cn/list_145/?md=145", "text": "红色屏障系列", "same_site": True},
        {"href": "https://kans.cn/list_15/?md=15", "text": "X肽系列", "same_site": True},
        {"href": "https://kans.cn/skin-care", "text": "护肤", "same_site": True},
    ]
    got = find_series_pages("https://kans.cn/list_27/?md=27", kans, limit=3)
    check("query 串不再挡住同形匹配",
          [g["url"] for g in got] == ["https://kans.cn/list_14/?md=14",
                                      "https://kans.cn/list_145/?md=145",
                                      "https://kans.cn/list_15/?md=15"],
          str([g["url"] for g in got]))
    check("总览页自己不算系列页", all("list_27" not in g["url"] for g in got))
    check("limit 生效", len(got) == 3, str(len(got)))

    # 谷雨那种无 query 的同形，仍走第一层
    guyu = [
        {"href": "https://www.guyu.com.cn/product/1.html", "text": "全部产品", "same_site": True},
        {"href": "https://www.guyu.com.cn/product/2.html", "text": "高山山参系列", "same_site": True},
        {"href": "https://www.guyu.com.cn/product/3.html", "text": "光甘草定系列", "same_site": True},
    ]
    g2 = find_series_pages("https://www.guyu.com.cn/product/1.html", guyu, limit=3)
    check("谷雨那种无 query 的同形仍认得",
          [x["url"] for x in g2] == ["https://www.guyu.com.cn/product/2.html",
                                     "https://www.guyu.com.cn/product/3.html"], str(g2))

    # 形状对不上时（总览被认成 /skin-care 这类品类页）靠"系列"两个字兜底
    g3 = find_series_pages("https://kans.cn/skin-care", kans, limit=3)
    check("形状对不上时用'系列'兜底",
          len(g3) == 3 and all("系列" in x["name"] for x in g3), str([x["name"] for x in g3]))

    # 别站的同形链接不能算自家系列（形状里带了主机就是为了这个）
    cross = [{"href": "https://other.com/list_9/?md=9", "text": "别的系列", "same_site": False}]
    check("别站的同形链接不算数", find_series_pages("https://kans.cn/list_27/?md=27", cross) == [])


def test_nav_keywords() -> None:
    print("\n[导航归类]")
    kw = {k: list(v) for k, v in (load_config().scrape.nav_keywords or {}).items()}
    nav = [
        {"href": "https://kans.cn/hots", "text": "热销", "same_site": True},
        {"href": "https://kans.cn/list_27/?md=27", "text": "蓝铜肽系列", "same_site": True},
        {"href": "https://kans.cn/skin-care", "text": "护肤", "same_site": True},
        {"href": "https://kans.cn/storys", "text": "品牌故事", "same_site": True},
    ]
    got = classify_nav(nav, kw)
    check("不写'产品中心'也认得出产品栏目",
          got.get("产品系列") == "https://kans.cn/list_27/?md=27", str(got))
    check("品牌故事没被产品系列抢走",
          got.get("品牌故事") == "https://kans.cn/storys", str(got))


def _fake_crawl(counts: list[int]) -> dict:
    """造一份 crawl：每个系列 count 个产品卡（名字不带系列名，免得被同名闸门滤掉）。"""
    titles = ["甲系列", "乙系列", "丙系列", "丁系列"]

    def card(prefix: str, i: int) -> dict:
        return {"name": f"{prefix}-{i}", "alt": "main", "text": f"{prefix}-{i}",
                "w": 1000, "h": 1000, "src": f"https://x/{prefix}-{i}.jpg"}

    series = []
    for title, n in zip(titles, counts):
        cards = [card(title[0], i) for i in range(n)]
        series.append({"name": title, "url": f"https://x/{title}.html",
                       "page": type("P", (), {"cards": cards})()})
    return {"series": series}


def test_product_pagination() -> None:
    print("\n[产品分页与系列对齐]")
    # 回归：从前把所有系列的产品拍平再按 4 个一组重切，标题却按系列顺序取，
    # 只有"每个系列恰好 4 个"才碰巧对（谷雨正是 3 系列 × 4）。
    # 韩束每系列七八个，于是标题写"玻色因紫金系列"、里面全是美白抚纹的产品。
    built = build_product_pages(_fake_crawl([8, 8, 8]), max_pages=3)
    check("三个系列 → 三页", len(built["pages"]) == 3, str(len(built["pages"])))
    for pg in built["pages"]:
        prefix = pg["heading"][0]  # 甲/乙/丙
        check(f"每页的产品都属于本页标题（{pg['heading']}）",
              bool(pg["items"]) and all(it["name"].startswith(prefix + "-") for it in pg["items"]),
              str([it["name"] for it in pg["items"]]))
    check("每页不超过 4 个", all(len(p["items"]) <= 4 for p in built["pages"]))
    check("放不下的报出来而不是静默丢", len(built["dropped"]) == 12, str(len(built["dropped"])))

    # 谷雨那种每系列恰好 4 个：结果必须和从前一致（3 页 × 4，不丢）
    g = build_product_pages(_fake_crawl([4, 4, 4]), max_pages=3)
    check("每系列 4 个仍是 3 页 × 4",
          [len(p["items"]) for p in g["pages"]] == [4, 4, 4] and g["dropped"] == [],
          str([len(p["items"]) for p in g["pages"]]))

    # 只有一个系列时，把省下的页给它，别白白丢掉一半产品
    one = build_product_pages(_fake_crawl([8]), max_pages=3)
    check("单系列 8 个摊成两页而不是丢掉 4 个",
          [len(p["items"]) for p in one["pages"]] == [4, 4] and one["dropped"] == [],
          str([len(p["items"]) for p in one["pages"]]))

    check("一个系列都没有时是空页表",
          build_product_pages({"series": []})["pages"] == [])


def test_rel_for_web() -> None:
    print("\n[图片路径 → 浏览器 URL]")
    # 盘上两种写法都有；只认绝对路径的那种会让整个槽位网格静默变空，
    # 看起来像一张图都没抓到（这次就是踩在这个上）。
    base = Path("/proj") / "runs" / "品牌_20261013_222633"
    want = "/runs/品牌_20261013_222633/images/pool/a.png"
    abs_local = str(base / "images" / "pool" / "a.png")
    rel_local = str(Path("runs") / base.name / "images" / "pool" / "a.png")

    check("绝对路径", rel_for_web(base, abs_local) == want, str(rel_for_web(base, abs_local)))
    check("相对路径（从项目根算）", rel_for_web(base, rel_local) == want,
          str(rel_for_web(base, rel_local)))
    check("空值 → None", rel_for_web(base, None) is None)
    check("不相干的路径 → None", rel_for_web(base, "/somewhere/else/a.png") is None)
    check("另一个 run 的相对路径 → None",
          rel_for_web(base, "runs/别的品牌_20260101_000000/images/pool/a.png") is None)


def test_image_key() -> None:
    print("\n[图片身份（去重用）]")
    # 同一个 src 的不同 query 要算同一张图；手动选的图没有 src，只能靠本地文件名认。
    a = image_key({"src": "https://x/a.png?1", "local": r"runs\r\images\pool\pool_aaa.png"})
    b = image_key({"src": "https://x/a.png?2", "local": None})
    c = image_key({"src": None, "local": "runs/r/images/pool/pool_aaa.png"})
    d = image_key({"src": "https://x/b.png", "local": r"runs\r\images\pool\pool_bbb.png"})
    check("query 不同算同一张", a & b, str(a & b))
    check("手动选的图（无 src）靠文件名认出", a & c, str(a & c))
    check("不同的图不相交", not (a & d), str(a & d))
    check("空 entry 返回空集合", image_key({}) == set())


def test_strict_slots() -> None:
    print("\n[「必须是某样东西」的槽]")
    # 踩过的：代言人位摆上了一张产品图。那张图比例刚好（0.61 vs 目标 0.53）、
    # 分辨率也够，于是拿到 6.6 分——而"文字含代言"只值 1.5 分，ratio 一个人就 5.0。
    # 一个产品图放进代言人位不是"差一点的代言人"，是根本不是。
    from brandkit.assign import auto_assign, want_hit
    from brandkit.slots import build_slots

    hero = next(s for s in build_slots(1) if s.id == "cover_hero_1")
    product_shot = {"name": "蓝铜肽水泡组", "alt": "", "src": "https://x/a.png",
                    "local": "runs/x/images/pool/a.png", "w": 500, "h": 820}
    person = {"name": "韩束 全球代言人", "alt": "韩束 全球代言人", "src": "https://x/b.jpg",
              "local": "runs/x/images/pool/b.jpg", "w": 500, "h": 900}

    check("比例好但不是人的图命中不了 want", want_hit(hero, product_shot) is None)
    check("代言人图命中 want", want_hit(hero, person) == "代言")

    crawl = {"pages": {}, "series": [], "home": None}
    cfg = load_config()
    with_both = auto_assign(cfg, crawl, [product_shot, person], product_pages=1)
    picked = (with_both["assign"].get("cover_hero_1") or {}).get("src")
    check("代言人槽选的是人，不是比例刚好的产品图", picked == "https://x/b.jpg", str(picked))

    only_product = auto_assign(cfg, crawl, [product_shot], product_pages=1)
    check("图池里没有代言人图时，代言人槽宁可留空",
          "cover_hero_1" in (only_product["unfilled"] or []), str(only_product["unfilled"]))
    check("留空时没有硬塞那张产品图", "cover_hero_1" not in (only_product["assign"] or {}))

    logo = next(s for s in build_slots(1) if s.id == "cover_logo")
    check("logo 槽同样严格：产品图不算 logo",
          want_hit(logo, product_shot) is None and want_hit(logo, {"alt": "KANS 品牌标志"}) == "标志")
    # 韩束官网的真 logo 在一个 <div class="logo"> 里，alt 却是"韩束明星产品"——
    # 光看文字永远认不出来，只能靠容器标记。而它只有 240px 宽，min_px 会把它滤掉。
    from brandkit.scraper.site import _clean_images
    real_logo = {"src": "https://x/1720419783818174.png", "alt": "韩束明星产品",
                 "w": 240, "h": 60, "logo": True}
    check("容器标了 logo 就算命中", want_hit(logo, real_logo) is not None,
          str(want_hit(logo, real_logo)))
    check("取消标记后同一张图不再命中",
          want_hit(logo, {**real_logo, "logo": False}) is None)
    kept = _clean_images([real_logo, {**real_logo, "logo": False, "src": "https://x/small.png"}],
                         300, "https://x/")
    check("小尺寸的 logo 不会被 min_px 滤掉", any(e["src"].endswith("1720419783818174.png") for e in kept),
          str([e["src"] for e in kept]))
    check("小尺寸的非 logo 仍然被滤掉", not any(e["src"].endswith("small.png") for e in kept))
    # story_hero / timeline_1 故意**不**严格：大横幅本来就该能填这两个槽
    check("story_hero 不是严格槽", not (brandkit_hints().get("story_hero") or {}).get("strict"))
    check("timeline_1 不是严格槽", not (brandkit_hints().get("timeline_1") or {}).get("strict"))


def brandkit_hints() -> dict:
    from brandkit.assign import SLOT_HINTS

    return SLOT_HINTS


def test_picture_fingerprint() -> None:
    print("\n[图片近似重复]")
    # 图片搜索里同一张海报有多个 URL，每个 URL 都重新压过一遍：字节 sha1 不同
    # （实测那两张"同一张"代言人海报，像素平均只差 1/255），
    # 所以按 URL 或 sha1 去重都抓不到，只能按像素指纹比。
    import tempfile

    from PIL import Image

    from brandkit.prepare import _fingerprint, _same_picture

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        base = Image.new("RGB", (400, 700), (200, 30, 40))
        for y in range(0, 350):
            for x in range(0, 400, 2):
                base.putpixel((x, y), (250, 250, 250))
        a = tmp / "a.jpg"
        base.save(a, quality=95)
        b = tmp / "b.jpg"
        base.save(b, quality=55)          # 同一张画，重压一遍
        other = Image.new("RGB", (400, 700), (20, 200, 90))
        other.paste(base.crop((0, 0, 200, 350)), (200, 350))
        c = tmp / "c.jpg"
        other.save(c, quality=95)

        check("同一张图重压后 sha1 已经不同",
              hashlib.sha1(a.read_bytes()).hexdigest() != hashlib.sha1(b.read_bytes()).hexdigest())
        check("像素指纹认得出是同一张", _same_picture(_fingerprint(a), _fingerprint(b)),
              f"avg={_same_picture(_fingerprint(a), _fingerprint(b))}")
        check("不同的图判为不同", not _same_picture(_fingerprint(a), _fingerprint(c)))
        check("读不出来的路径返回 None", _fingerprint(tmp / "nope.png") is None)


def test_top_edge() -> None:
    print("\n[顶部文字信号]")
    # 用户要"纯净整洁"的代言人图。海报的标题/角标都堆在顶部，干净人像顶部是纯背景。
    # 没有 OCR、也不依赖视觉模型（那个额度常年不够），用顶部边缘密度近似。
    import tempfile

    from PIL import Image, ImageDraw

    from brandkit.assign import TEXT_BAND_EDGE
    from brandkit.prepare import _top_edge

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        clean = Image.new("RGB", (500, 900), (180, 30, 40))
        ImageDraw.Draw(clean).ellipse((120, 300, 380, 800), fill=(240, 220, 200))
        cp = tmp / "clean.jpg"
        clean.save(cp, quality=92)

        poster = clean.copy()
        d2 = ImageDraw.Draw(poster)
        for y in range(30, 150, 26):
            d2.rectangle((60, y, 440, y + 14), fill=(255, 255, 255))
        pp = tmp / "poster.jpg"
        poster.save(pp, quality=92)

        e_clean, e_poster = _top_edge(cp), _top_edge(pp)
        print(f"  clean={e_clean}  poster={e_poster}  阈值={TEXT_BAND_EDGE}")
        check("干净图低于阈值", e_clean is not None and e_clean < TEXT_BAND_EDGE, str(e_clean))
        check("压了标题的图高于阈值", e_poster is not None and e_poster > TEXT_BAND_EDGE, str(e_poster))
        check("读不出来的路径返回 None", _top_edge(tmp / "nope.png") is None)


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
    test_name_junk()
    test_series_discovery()
    test_nav_keywords()
    test_product_pagination()
    test_rel_for_web()
    test_image_key()
    test_strict_slots()
    test_picture_fingerprint()
    test_top_edge()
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
