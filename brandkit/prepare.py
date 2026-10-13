"""不需要 AI 的准备阶段：抓站 → 下图 → 配对 → 分槽 → 出草稿。

跑完这一步你就有一份可审阅的 `plan.json`：结构、产品名、每张图的来源
都来自官网真实数据，只有文案还是空的（等 AI 或手写）。

这样设计的好处：整条链路**不依赖模型也能端到端验收**，AI 接上后只是
把草稿里的占位文案换成写好的文案。
"""

from __future__ import annotations

import json
from pathlib import Path

from .assign import auto_assign, build_product_pages, is_junk, rank_candidates
from .config import Config
from .scraper.images import download_images, save_pool
from .scraper.site import crawl_site, save_crawl
from .slots import build_slots


def augment_with_search(
    cfg: Config,
    run_dir: Path,
    crawl: dict,
    pool: list[dict],
    assign: dict,
    brand: str,
    *,
    per_slot: int = 10,
    progress=None,
) -> dict:
    """给官网素材不够用的槽位补搜索候选。

    触发的槽位 = 未填的 + 待复核的（裁切或分辨率不足），且限于 SLOT_QUERIES 里
    定义了搜索词的那几个（代言人 / 品牌形象 / 活动）。

    **不自动选定搜索结果**，除非它明显优于当前选择：搜索的相关性远不如官网素材可控，
    而且代言人图涉及艺人肖像，该由人点一下。
    """
    from .assign import rank_candidates, score_for_slot
    from .scraper.images import download_images
    from .scraper.search import queries_for, search_images

    slot_ids = set(assign.get("unfilled") or []) | {
        r["slot"] for r in (assign.get("image_review") or [])
    }
    targets = [s for s in slot_ids if queries_for(s, brand)]
    report: dict[str, dict] = {}
    if not targets:
        return report

    slots = {s.id: s for s in build_slots(max(len((crawl.get("series") or [])), 1))}
    for slot_id in sorted(targets):
        slot = slots.get(slot_id)
        if slot is None:
            continue
        found: list[dict] = []
        for query in queries_for(slot_id, brand)[:2]:
            found += search_images(query, limit=per_slot)
        found = [f for f in found if f.get("src")]
        if not found:
            report[slot_id] = {"queries": queries_for(slot_id, brand), "found": 0,
                               "note": "两个引擎都没返回结果"}
            continue
        if progress:
            progress(f"图片搜索 {slot_id}：{len(found)} 条候选")

        records = download_images(cfg, run_dir, found, prefix=f"search_{slot_id}",
                                  referer="https://image.baidu.com/")
        local = [r for r in records if r.get("local")]
        ranked = rank_candidates(slot, local, crawl, limit=per_slot)
        current = (assign.get("assign") or {}).get(slot_id)
        report[slot_id] = {
            "queries": queries_for(slot_id, brand),
            "found": len(found), "downloaded": len(local),
            "candidates": [
                {"local": c.get("local"), "src": c.get("src"), "alt": c.get("alt"),
                 "score": c.get("score"), "reasons": c.get("reasons"),
                 "dims": f"{c.get('w')}x{c.get('h')}",
                 # 带上来源：搜索来的图可能带社交平台水印或有版权问题，
                 # 界面要把出处显示出来，人才判断得了
                 "engine": c.get("engine"), "from_site": c.get("from_site")}
                for c in ranked[:per_slot]
            ],
            "adopted": False,
            "note": "候选已下载，可在工作台里点选；没有自动替换",
        }
        # 只有当搜索结果的当前分明显高于官网素材时才自动采纳
        if ranked and (current is None or ranked[0]["score"] > current.get("score", 0) + 1.0):
            assign.setdefault("assign", {})[slot_id] = ranked[0]
            report[slot_id]["adopted"] = True
            report[slot_id]["note"] = "搜索结果明显优于官网素材，已自动采纳（仍可在界面里换）"
            if slot_id in (assign.get("unfilled") or []):
                assign["unfilled"].remove(slot_id)
            # 这个槽已经换过图了，之前那条"待复核"提示是针对旧图算的，留着会误导
            assign["image_review"] = [
                r for r in (assign.get("image_review") or []) if r["slot"] != slot_id
            ]
    return report


def prepare_from_site(
    cfg: Config,
    run_dir: str | Path,
    site_url: str,
    *,
    brand_name: str = "",
    product_limit: int | None = None,
    with_search: bool = True,
    progress=None,
) -> dict:
    """抓站并产出 plan.json。返回 plan。"""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)

    def note(msg: str) -> None:
        print(f"  {msg}")
        if progress:
            progress(msg)

    note(f"抓取 {site_url}")
    crawl = crawl_site(cfg, site_url)
    save_crawl(run_dir, crawl)
    home = crawl.get("home")
    if not home or not home.ok:
        raise RuntimeError(f"首页打不开：{(crawl.get('errors') or [{}])[0].get('error', '未知')}")
    note(f"首页 {home.title[:40]}；语义页 {list((crawl.get('semantic') or {}).keys())}")
    note(f"系列页 {len(crawl.get('series') or [])} 个")

    # 图片池：排除明显的二维码/图标，再下载
    pool_raw = [e for e in (crawl.get("images") or []) if not is_junk(e)]
    if product_limit:
        pool_raw = pool_raw[:product_limit]
    note(f"图片池 {len(pool_raw)} 张，开始下载")
    pool = download_images(cfg, run_dir, pool_raw, prefix="pool", referer=site_url)
    pool = [p for p in pool if p.get("local")]
    save_pool(run_dir, pool)
    note(f"下载成功 {len(pool)} 张")

    # 产品：走官网的系列结构，配对由官网给
    built = build_product_pages(crawl, max_pages=int(cfg.template.product_pages))
    note(f"产品页 {len(built['pages'])} 页：{[p['heading'] for p in built['pages']]}")

    # 非产品槽位：打分排序选图
    assign = auto_assign(cfg, crawl, pool, product_pages=max(len(built["pages"]), 1))

    # 官网素材不够用的槽位，补一轮图片搜索候选（代言人那两张通常只有这条路）
    brand_for_search = brand_name or (home.title.split("-")[0].strip() if home.title else "")
    search_report: dict = {}
    if with_search and brand_for_search:
        search_report = augment_with_search(
            cfg, run_dir, crawl, pool, assign, brand_for_search, progress=progress
        )

    # 把产品图和本地文件对上
    local_by_src = {p["src"].split("?")[0]: p["local"] for p in pool}
    product_pages_out: list[dict] = []
    counter = 0
    for page in built["pages"]:
        items = []
        for item in page["items"]:
            counter += 1
            src = (item.get("src") or "").split("?")[0]
            items.append({
                "name": item.get("name") or f"产品 {counter}",
                "slot": f"product_{counter:02d}",
                "src": item.get("src"),
                "local": local_by_src.get(src),
            })
        product_pages_out.append({"heading": page["heading"], "items": items})

    slots = build_slots(max(len(product_pages_out), 1))
    image_map: dict[str, dict] = {}
    for sid, entry in assign["assign"].items():
        image_map[sid] = {
            "local": entry.get("local"), "src": entry.get("src"),
            "alt": entry.get("alt"), "score": entry.get("score"),
            "reasons": entry.get("reasons"),
        }
    for page in product_pages_out:
        for item in page["items"]:
            if item.get("local"):
                image_map[item["slot"]] = {
                    "local": item["local"], "src": item["src"],
                    "alt": item["name"], "score": None,
                    "reasons": ["官网产品系列页的成对卡片"],
                }

    unfilled = [s.id for s in slots if s.id not in image_map]
    plan = {
        "brand": {
            "name": brand_name or (home.title.split("-")[0].strip() if home.title else ""),
            "official_site": site_url,
            "cover_title": "每天认识一个品牌",
            "cover_label": "",
        },
        "story": {"heading": "品牌大事件", "text": ""},
        "timeline": {"heading": "发展历程", "nodes": []},
        "products": {"pages": product_pages_out},
        "meta": {"account_name": cfg.account_name, "colors": {}},
        "images": image_map,
        "candidates": {
            k: [{kk: c.get(kk) for kk in ("src", "alt", "score", "reasons", "local")}
                for c in v[:5]]
            for k, v in (assign.get("candidates") or {}).items()
        },
        "unfilled_slots": unfilled,
        "image_review": assign.get("image_review") or [],
        "search_candidates": search_report,
        "dropped_products": built.get("dropped") or [],
        "crawl_errors": crawl.get("errors") or [],
        "semantic_pages": crawl.get("semantic") or {},
        "note": "文案为空，等 AI 或人工填写；images 里的 local 指向已下载并预裁的本地文件",
    }
    (run_dir / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    note(f"草稿 plan.json 已写出；未填槽位 {len(unfilled)} 个：{unfilled}")
    return plan


def plan_to_content(plan: dict, product_pages: int | None = None) -> dict:
    """把 plan 转成 render_card 需要的 content 结构。"""
    content = {
        "brand": plan.get("brand") or {},
        "story": plan.get("story") or {},
        "timeline": plan.get("timeline") or {"nodes": []},
        "products": plan.get("products") or {"pages": []},
        "meta": plan.get("meta") or {},
    }
    return content


def slot_sources_from_plan(plan: dict, cfg: Config | None = None, run_dir=None) -> dict[str, str]:
    """plan 里的 images -> {槽位: 本地图片路径}

    手工填了远程链接的槽位（界面上直接粘 URL）会先下载到本地——
    成品卡片的图必须落在本地，否则链接一失效，卡片就变白图。
    """
    out: dict[str, str] = {}
    remote: list[tuple[str, str]] = []
    for sid, entry in (plan.get("images") or {}).items():
        if entry.get("local"):
            out[sid] = entry["local"]
        elif entry.get("src") and entry.get("remote"):
            remote.append((sid, entry["src"]))

    if remote and cfg is not None and run_dir is not None:
        from .scraper.images import download_images

        entries = [{"src": url, "alt": ""} for _, url in remote]
        records = download_images(cfg, run_dir, entries, prefix="manual")
        for (sid, url), rec in zip(remote, records):
            if rec.get("local"):
                out[sid] = rec["local"]
                plan["images"][sid]["local"] = rec["local"]
            else:
                print(f"  ! 手动指定的链接下载失败 {sid}: {rec.get('error')}")
    return out
