"""不需要 AI 的准备阶段：抓站 → 下图 → 配对 → 分槽 → 出草稿。

跑完这一步你就有一份可审阅的 `plan.json`：结构、产品名、每张图的来源
都来自官网真实数据，只有文案还是空的（等 AI 或手写）。

这样设计的好处：整条链路**不依赖模型也能端到端验收**，AI 接上后只是
把草稿里的占位文案换成写好的文案。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .assign import auto_assign, build_product_pages, is_junk, rank_candidates
from .config import Config
from .imageops.quality import top_edge as _top_edge
from .scraper.images import download_images, save_pool
from .scraper.site import crawl_site, save_crawl
from .slots import build_slots


def _fingerprint(path) -> bytes | None:
    """16x16 灰度指纹，用来判"这是不是同一张图"。

    图片搜索里同一张海报往往有好几个 URL，而且每个 URL 的字节都重新压过一遍
    （实测两张"同一张"代言人海报：字节 sha1 不同，像素平均只差 1/255、最大 20）。
    所以按 **URL 或 sha1 去重都抓不到**，只能按像素比。
    """
    try:
        from PIL import Image

        with Image.open(path) as im:
            return im.convert("L").resize((16, 16)).tobytes()
    except Exception:
        return None


def _same_picture(a: bytes | None, b: bytes | None, tol: float = 4.0) -> bool:
    """两张指纹是不是同一张图。tol 是 16x16 灰度下的平均绝对差。"""
    if not a or not b:
        return False
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a) <= tol


_NAME_STOP = {
    "韩束", "品牌", "全球", "中国", "官方", "代言", "大使", "演员", "艺人", "歌手",
    "明星", "活动", "直播", "官宣", "视频", "高清", "写真", "壁纸", "美图", "女神",
    "男神", "生图", "美女", "上美", "集团", "系列", "新品", "产品", "护肤", "彩妆",
    "洗护", "男士", "大片", "品牌故事", "品牌代言人", "全球代言人", "担任", "出任",
    "成为", "亮相", "携手", "品牌全球", "全球品牌",
}
_NAME_PATTERNS = (
    # 「韩束官宣演员刘浩存为品牌全球代言人」→ 刘浩存（后面紧跟动词/标点）
    re.compile(
        r"(?:代言人|演员|艺人|歌手|大使)[：:\s]*([一-鿿]{2,3})"
        r"(?=[为出任担成亮携的，,。.\s]|$|韩束|品牌)"
    ),
    # 「【丁禹兮】20241205 ...」
    re.compile(r"[【\[]([一-鿿]{2,3})[】\]]"),
    # 「丁禹兮韩束品牌全球代言人」「王嘉尔×韩束」
    re.compile(r"([一-鿿]{2,3})(?:韩束|×)"),
    # 话题标签：「#刘浩存韩束品牌...」
    re.compile(r"#([一-鿿]{2,3})(?:韩束|品牌|代言|#)"),
    # 「赵今麦 #韩束品牌代言人」
    re.compile(r"^([一-鿿]{2,3})\s*#"),
)


def _names_from_results(records: list[dict]) -> list[str]:
    """从搜索结果标题里捞人名，用来补一轮「人名 + 写真 高清」。

    品牌名 + "代言人" 的查询总是先返回官宣 KV；干净人像通常挂在人名写真下面。
    结果标题里经常直接写「丁禹兮韩束品牌全球代言人」「韩束官宣演员刘浩存…」，
    所以做一层很保守的抽取：只认「代言人/演员/艺人」后面的名字、话题标签、
    以及标题开头紧挨品牌名的名字；常见词直接丢掉。
    """
    from collections import Counter

    counts: Counter[str] = Counter()
    for r in records:
        text = " ".join(
            str(r.get(k) or "") for k in ("from_site", "alt", "text", "page_title")
        )
        for pattern in _NAME_PATTERNS:
            for name in pattern.findall(text):
                if name in _NAME_STOP:
                    continue
                # 「王嘉尔成为韩束…」这类会把动词一起截进来
                if name.endswith(("成为", "担任", "出任", "亮相", "携手", "官宣", "品牌", "为", "的")):
                    continue
                counts[name] += 1
    # 至少出现两次才当作人名：只出现一次的多半是"生图/美女"这类泛词或噪声。
    return [name for name, count in counts.most_common(4) if count >= 2][:2]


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
    from .assign import (
        PRODUCT_HINTS,
        SLOT_HINTS,
        _prefer_clean_ok,
        image_key,
        rank_candidates,
        score_for_slot,
        want_hit,
    )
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
    # 已被别的槽占用的图（含 auto_assign 刚定下来的那 5 个固定槽）。
    # 搜索采纳必须查这个集合，否则两个代言人槽会各自挑中同一张海报。
    used: set[str] = set()
    used_names: set[str] = set()
    prints: list[bytes] = []
    for v in (assign.get("assign") or {}).values():
        used |= image_key(v)
        fp = _fingerprint(v.get("local")) if v.get("local") else None
        if fp:
            prints.append(fp)
    for slot_id in sorted(targets):
        slot = slots.get(slot_id)
        if slot is None:
            continue
        found: list[dict] = []
        searched = queries_for(slot_id, brand)[:2]
        for query in searched:
            found += search_images(query, limit=per_slot)
        if slot_id.startswith("cover_hero"):
            # 品牌名 + 代言人的查询先返回官宣海报；从结果标题里提取人名，
            # 再补一轮「人名 + 写真 高清」，干净人像通常在这一轮里。
            # 每个槽只补一个人名，并避开另一个代言人槽已经用过的人名，
            # 免得封面两个位置出现同一个人的两张照片。
            names = [n for n in _names_from_results(found) if n not in used_names][:1]
            for name in names:
                used_names.add(name)
                query = f"{name} 写真 高清"
                searched.append(query)
                extra = search_images(query, limit=max(6, per_slot // 2))
                # 人名查询本身就说明了相关性：写真标题里不一定再写"代言人"。
                # 但只有标题/描述真的含这个人名才放行——否则搜索引擎会混进
                # 别的女明星或泛泛的"高清美女壁纸"。
                for r in extra:
                    src_text = " ".join(
                        str(r.get(k) or "") for k in ("from_site", "text")
                    )
                    if name in src_text:
                        r["person_query"] = name
                found += extra
        found = [f for f in found if f.get("src")]
        # 同一张图会在百度/Bing/人名查询里重复出现，先按 URL 去重
        uniq: list[dict] = []
        seen_src: set[str] = set()
        for f in found:
            key = (f.get("src") or "").split("?")[0]
            if key and key not in seen_src:
                seen_src.add(key)
                uniq.append(f)
        found = uniq
        if not found:
            report[slot_id] = {"queries": searched, "found": 0,
                               "note": "两个引擎都没返回结果"}
            continue
        if progress:
            progress(f"图片搜索 {slot_id}：{len(found)} 条候选")

        records = download_images(cfg, run_dir, found, prefix=f"search_{slot_id}",
                                  referer="https://image.baidu.com/")
        # 别的槽已经用掉的图不能再进候选，**同一批候选里的近似重复也去掉**。
        # 这条以前漏了：两个代言人槽各查各的，各自都挑中同一张海报（百度上同一张
        # 海报有多个 URL，每个都重压过一遍），于是封面上并排两张一模一样的代言人照。
        # URL 和 sha1 都抓不到这种重复，只能按像素指纹比。
        local: list[dict] = []
        fresh: list[bytes] = []
        for r in records:
            if not r.get("local"):
                continue
            fp = _fingerprint(r["local"])
            if any(_same_picture(fp, old) for old in (*prints, *fresh)):
                continue
            fresh.append(fp)
            local.append(r)
        for r in local:
            r["top_edge"] = _top_edge(r["local"])
        ranked = rank_candidates(slot, local, crawl, limit=per_slot, exclude=used)
        # strict 槽（logo、代言人）在**搜索侧**也要过同一道闸：搜索结果的 alt 是
        # 搜索引擎给的标题，同样能判 want。不加这一步，一张"KANS 品牌手册鉴赏"
        # 的海报、甚至一瓶产品图，都可能因为比例合适被选进代言人位。
        hints = SLOT_HINTS.get(slot.id, PRODUCT_HINTS)
        if hints.get("strict"):
            # 人名写真查询本身就是强相关，标题里不必再出现"代言人"
            ranked = [r for r in ranked if want_hit(slot, r) or r.get("person_query")]
        # 代言人槽的硬门槛：高清 + 无字 + 不裁掉太多人物。不达标的仍留在候选里
        # 供人工挑，但不自动采纳——用户明确不要低清、带字的官宣海报。
        adoptable = ranked
        if hints.get("prefer_clean"):
            adoptable = [r for r in ranked if _prefer_clean_ok(r, slot, hints)]
        current = (assign.get("assign") or {}).get(slot_id)
        current_ok = current is not None and (
            not hints.get("prefer_clean") or _prefer_clean_ok(current, slot, hints)
        )
        report[slot_id] = {
            "queries": searched,
            "found": len(found), "downloaded": len(local),
            "candidates": [
                {"local": c.get("local"), "src": c.get("src"), "alt": c.get("alt"),
                 "score": c.get("score"), "reasons": c.get("reasons"),
                 "dims": f"{c.get('w')}x{c.get('h')}",
                 "top_edge": c.get("top_edge"),
                 # 这个候选是否过了"高清 + 无字"的自动采纳门槛
                 "clean_ok": _prefer_clean_ok(c, slot, hints)
                 if hints.get("prefer_clean") else None,
                 # 带上来源：搜索来的图可能带社交平台水印或有版权问题，
                 # 界面要把出处显示出来，人才判断得了
                 "engine": c.get("engine"), "from_site": c.get("from_site"),
                 "person_query": c.get("person_query")}
                for c in ranked[:per_slot]
            ],
            "adopted": False,
            "note": "候选已下载，可在工作台里点选；没有自动替换",
        }
        if hints.get("prefer_clean") and not adoptable:
            report[slot_id]["note"] = (
                "候选里没有同时满足高清、无字的人像；未自动替换。"
                "可在候选里手动挑，或用「人名 + 写真 高清」再搜。"
            )
        # 只有在达标候选里明显更好、或当前图本身不达标时才自动采纳。
        # 后者保证"官网/旧搜索给了一张带字海报"时，干净人像即使分数低一点也会顶上。
        if adoptable and (
            current is None
            or not current_ok
            or adoptable[0]["score"] > current.get("score", 0) + 1.0
        ):
            best = adoptable[0]
            assign.setdefault("assign", {})[slot_id] = best
            used |= image_key(best)
            fp = _fingerprint(best.get("local"))
            if fp:
                prints.append(fp)
            report[slot_id]["adopted"] = True
            report[slot_id]["note"] = (
                "搜索到高清无字人像，已自动采纳（仍可在界面里换）"
                if hints.get("prefer_clean")
                else "搜索结果明显优于官网素材，已自动采纳（仍可在界面里换）"
            )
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
    nav_fallback=None,
) -> dict:
    """抓站并产出 plan.json。返回 plan。

    nav_fallback 是可选的模型兜底（规则版认不出导航栏目时才会被调用），由调用方传进来——
    这一层保持与 AI 无关，`--skip-ai` 下传 None 就一个模型调用都没有。
    """
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)

    def note(msg: str) -> None:
        print(f"  {msg}")
        if progress:
            progress(msg)

    note(f"抓取 {site_url}")
    crawl = crawl_site(cfg, site_url, nav_fallback=nav_fallback)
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
            # 顶部边缘密度（"这张图上面有没有压字"），留着便于复核为什么选了这张
            "top_edge": entry.get("top_edge"),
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
