"""把各阶段串成一个可断点续跑的流程。

分阶段的好处很实际：改了配色不必重跑抓取，改了文案不必重跑下载，
文案被合规检查打回也不必重新调模型——每一阶段的产物都落在 run 目录里。

    阶段 1 prepare  抓站 → 下图 → 配对 → 分槽        （不需要 AI）
    阶段 2 compose  写文案 + 抽取带来源的事实          （需要 AI）
    阶段 3 refine   合规检查 + 产品图核对（可选视觉）    （合规不需要 AI）
    阶段 4 render   排版 → 截图 → 出发布文案           （不需要 AI）
"""

from __future__ import annotations

import json
from pathlib import Path

from . import compliance
from .ai.brand_color import ask as ask_brand_color
from .ai.client import AIClient, AIError, InsufficientCredits
from .ai.compose import compose, to_content
from .ai.copy_pack import make_copy_pack, save_markdown
from .ai.nav_classify import classify_nav as nav_classify
from .ai.product_match import match_products
from .config import Config
from .palette import apply as apply_palette
from .pipeline import run_card
from .prepare import prepare_from_site, slot_sources_from_plan
from .text import sanitize


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _read(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# --- 阶段 1 ---
def stage_prepare(
    cfg: Config, run_dir: Path, site_url: str, brand: str = "",
    progress=None, *, allow_ai: bool = True
) -> dict:
    """抓首页 + 语义页 → plan.json。

    allow_ai=False 时一个模型调用都不发（`--skip-ai` 走这条）。
    规则版关键词认不出的导航栏目才叫模型兜一次：多数站点根本走不到这一步，
    但这正是"官网不写产品中心、直接把系列名挂导航里"的那类站点唯一的出路。
    """
    nav_fallback = None
    if allow_ai:
        def nav_fallback(links: list[dict], roles: list[str]) -> dict:
            note = progress or (lambda m: None)
            note("导航规则没认全，叫模型兜一次：" + "、".join(roles))
            client = AIClient.from_config(cfg, log_path=run_dir / "ai_calls.jsonl")
            try:
                return nav_classify(client, links, roles)
            except AIError as exc:
                # 抓站不能因为网关没额度就整个失败——少认一个栏目，别的照抓
                note(f"导航模型兜底不可用：{exc}")
                return {}
            finally:
                client.close()

    return prepare_from_site(cfg, run_dir, site_url, brand_name=brand,
                             progress=progress, nav_fallback=nav_fallback)


# --- 阶段 2 ---
def stage_compose(
    cfg: Config, run_dir: Path, plan: dict, brand_hint: str = "", progress=None
) -> dict:
    """调用模型写文案、抽事实。产出 content.json（含校验后的事实）。"""
    crawl = _read(run_dir / "crawl.json")
    sources = crawl.get("texts") or []
    if not sources:
        raise RuntimeError("crawl.json 里没有正文，抓取阶段可能失败了")

    scraped_pages = [
        {"heading": p.get("heading"), "items": p.get("items") or []}
        for p in ((plan.get("products") or {}).get("pages") or [])
    ]

    def say(msg: str) -> None:
        if progress:
            progress(msg)

    # 写文案是一次 60 秒上下、中途没有任何输出的模型调用。工作台只看得到一个不动
    # 的"生成中…"，跟卡死没区别——所以在调用前后各留一句心跳，让它看起来是活的。
    say(f"开始写文案：{len(sources)} 段官网正文，模型 {cfg.ai.model}")
    client = AIClient.from_config(cfg, log_path=run_dir / "ai_calls.jsonl")
    try:
        result = compose(
            client,
            cfg,
            brand_hint=brand_hint or (plan.get("brand") or {}).get("name") or "",
            sources=sources,
            scraped_pages=scraped_pages,
            product_pages=max(len(scraped_pages), 1),
        )
    finally:
        usage = client.usage_summary()
        client.close()

    say(f"模型返回：{usage['calls']} 次调用、{usage['completion_tokens']} 输出 token、"
        f"{usage['cost_usd']} USD")

    payload = result["payload"]
    # 角括号从最终 content 里统一去掉（含 plan 里带过来的品牌名/系列名），见 brandkit/text.py
    content = sanitize(to_content(payload, plan))

    # 品牌配色：官网 logo 有颜色就取它的主色；logo 是黑白字标时素材里没有色相，
    # 才问一次模型要品牌常用色。两者都拿不到就留给 render 阶段回退到 config 兜底。
    # 写进 content.json，人工改色时以文件里的为准。
    sources = slot_sources_from_plan(plan, cfg, run_dir)
    palette_info = apply_palette(content, sources)
    brand_name = brand_hint or (plan.get("brand") or {}).get("name") or ""
    if palette_info["source"] == "fallback" and brand_name:
        try:
            client = AIClient.from_config(cfg, log_path=run_dir / "ai_calls.jsonl")
            try:
                picked = ask_brand_color(client, brand_name)
            finally:
                client.close()
            if picked:
                palette_info = apply_palette(content, sources, brand_rgb=picked[0])
                palette_info["model_reply"] = picked[1]
        except (AIError, InsufficientCredits) as exc:
            palette_info["model_error"] = str(exc)[:120]

    _write(run_dir / "ai_compose.json", {
        "payload": payload,
        "validation": result["validation"],
        "over_budget": [{k: v for k, v in o.items() if k != "text"} for o in result["over_budget"]],
        "repairs": result["repairs"],
        "palette": palette_info,
        "timeline": result.get("timeline"),
        "usage": usage,
    })
    _write(run_dir / "facts.json", {
        "facts": payload.get("facts") or [],
        "unsourced_or_weak": payload.get("unsourced_or_weak") or [],
        "validation": result["validation"],
        "sources": [{"role": s.get("role"), "url": s.get("url"), "title": s.get("title")}
                    for s in sources],
    })
    _write(run_dir / "content.json", content)
    say("content.json 已写出")
    return content


# --- 阶段 3 ---
def stage_refine(cfg: Config, run_dir: Path, content: dict) -> dict:
    """合规检查 + 产品图核对。合规是纯规则，不花模型调用。"""
    hits = compliance.check(content, list((cfg.compliance or {}).get("banned_words") or []))
    _write(run_dir / "compliance.json", compliance.summarize(hits))

    vision = {"matches": [], "changed": [], "unresolved": [], "skipped": "未启用"}
    if cfg.ai.vision_matcher:
        plan = _read(run_dir / "plan.json")
        sources = slot_sources_from_plan(plan, cfg, run_dir)
        items: list[dict] = []
        for page in ((content.get("products") or {}).get("pages")) or []:
            for item in page.get("items") or []:
                local = sources.get(item.get("slot") or "")
                items.append({"name": item.get("name") or "", "local": local,
                              "slot": item.get("slot")})
        if items:
            client = AIClient.from_config(cfg, log_path=run_dir / "ai_calls.jsonl")
            try:
                vision = match_products(client, cfg, items=items)
            except AIError as exc:
                vision = {"matches": [], "changed": [], "unresolved": [],
                          "skipped": f"视觉核对不可用：{str(exc)[:120]}"}
            finally:
                client.close()
    _write(run_dir / "vision_match.json", vision)

    return {
        "compliance": compliance.summarize(hits),
        "vision": vision,
        "needs_review": bool(hits) or bool((vision or {}).get("changed")),
    }


# --- 阶段 4 ---
def stage_render(cfg: Config, run_dir: Path, content: dict, *, export_jpeg=None) -> dict:
    plan = _read(run_dir / "plan.json") or {}
    sources = slot_sources_from_plan(plan, cfg, run_dir)
    # 品牌素材人像的"完整图 + 底色留白"写在 plan 里，工作台重渲染也必须沿用；
    # 只把留白烘进源图会在下一次 run_card 按比例重裁时静默失效。
    framing = plan.get("image_framing") or {}
    report = run_card(
        cfg, run_dir, content,
        slot_sources=sources,
        export_jpeg=export_jpeg,
        contain_slots=set(framing.get("contain") or []),
        portrait_slots=set(framing.get("people") or []),
        matte=framing.get("matte"),
    )

    # 发布文案
    products = [it.get("name") for p in ((content.get("products") or {}).get("pages")) or []
                for it in (p.get("items") or [])]
    pack = None
    try:
        client = AIClient.from_config(cfg, log_path=run_dir / "ai_calls.jsonl")
        try:
            pack = make_copy_pack(
                client,
                brand=(content.get("brand") or {}).get("name") or "",
                story=(content.get("story") or {}).get("text") or "",
                timeline=((content.get("timeline") or {}).get("nodes")) or [],
                products=products,
            )
        finally:
            client.close()
        save_markdown(pack, (content.get("brand") or {}).get("name") or "", run_dir / "copy.md")
        copy_hits = compliance.check_copy_pack(pack, list((cfg.compliance or {}).get("banned_words") or []))
        _write(run_dir / "copy_pack.json", {**pack, "compliance": copy_hits})
    except (AIError, Exception) as exc:  # 文案失败不该让成品图白跑
        _write(run_dir / "copy_pack.json", {"error": str(exc)[:300]})

    report["copy_pack"] = str(run_dir / "copy.md") if pack else None
    _write(run_dir / "report.json", report)
    return report


def run_all(
    cfg: Config,
    run_dir: Path,
    *,
    site_url: str,
    brand: str = "",
    skip_ai: bool = False,
    export_jpeg=None,
    progress=None,
) -> dict:
    """从头跑完。skip_ai 时用抓取到的结构出一版只有图片没有文案的卡片。"""
    plan = stage_prepare(cfg, run_dir, site_url, brand, progress=progress,
                         allow_ai=not skip_ai)
    content = {
        "brand": plan.get("brand") or {},
        "story": plan.get("story") or {},
        "timeline": plan.get("timeline") or {"nodes": []},
        "products": plan.get("products") or {"pages": []},
        "meta": plan.get("meta") or {},
    }
    stages: dict = {"prepare": {k: plan.get(k) for k in
                                ("unfilled_slots", "image_review", "dropped_products",
                                 "crawl_errors", "semantic_pages")}}
    if not skip_ai:
        content = stage_compose(cfg, run_dir, plan, brand_hint=brand, progress=progress)
        stages["compose"] = {"usage": _read(run_dir / "ai_compose.json").get("usage")}
        stages["refine"] = stage_refine(cfg, run_dir, content)
    report = stage_render(cfg, run_dir, content, export_jpeg=export_jpeg)
    stages["render"] = {"pages": report.get("pages"), "overflow": report.get("overflow"),
                        "missing": report.get("missing")}
    _write(run_dir / "stages.json", stages)
    return {"plan": plan, "content": content, "report": report, "stages": stages}


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="从品牌名跑出成品卡片")
    ap.add_argument("brand", help="品牌名")
    ap.add_argument("--site", required=True, help="官网地址")
    ap.add_argument("--run-dir", help="输出目录，默认 runs/<品牌>_<时间戳>")
    ap.add_argument("--skip-ai", action="store_true", help="不调模型，只出结构")
    ap.add_argument("--jpeg", action="store_true", help="额外导出 JPEG")
    args = ap.parse_args(argv)

    from .config import load_config
    from .pipeline import new_run_dir

    cfg = load_config()
    run_dir = Path(args.run_dir) if args.run_dir else new_run_dir(cfg, args.brand)
    print(f"输出目录: {run_dir}")

    try:
        out = run_all(cfg, run_dir, site_url=args.site, brand=args.brand,
                      skip_ai=args.skip_ai, export_jpeg=args.jpeg)
    except InsufficientCredits as exc:
        print(f"\n模型额度问题：\n  {exc}")
        return 2

    report = out["report"]
    print(f"\n成品: {report['slides']} 页 -> {run_dir / 'output'}")
    if report.get("missing"):
        print(f"缺图槽位: {report['missing']}")
    if report.get("overflow"):
        print(f"版面溢出: {len(report['overflow'])} 处")
    if out["stages"].get("refine", {}).get("compliance", {}).get("total"):
        print(f"合规命中: {out['stages']['refine']['compliance']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
