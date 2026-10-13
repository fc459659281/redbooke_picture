"""一次调用产出全部文案与结构，然后校验、回炉。

为什么把"事实抽取"和"文案写作"合成一次调用：分两次意味着把同一份正文喂两遍，
而正文是这个流程里最大的 token 消耗。合成一次，再对超字数的字段单独回炉，
总花费更低，且回炉只针对真正出问题的那几个字段。

产品名和产品图**不用模型写**——那是官网自己给的成对关系，直接用抓取结果，
模型只负责给每页写个标题。否则它会把产品名改写或编造。
"""

from __future__ import annotations

import json

from ..config import Config
from .client import AIClient
from .prompts import compose_prompt, repair_prompt
from .sources import count_chars, validate_budgets, validate_sources


def _get_path(data: dict, path: str):
    cur = data
    for key in path.split("."):
        if isinstance(cur, list):
            cur = cur[int(key)]
        else:
            cur = cur.get(key) if isinstance(cur, dict) else None
        if cur is None:
            return None
    return cur


def _set_path(data: dict, path: str, value) -> bool:
    keys = path.split(".")
    cur = data
    for key in keys[:-1]:
        if isinstance(cur, list):
            cur = cur[int(key)]
        elif isinstance(cur, dict):
            if key not in cur or cur[key] is None:
                return False
            cur = cur[key]
        else:
            return False
    last = keys[-1]
    if isinstance(cur, list):
        cur[int(last)] = value
    elif isinstance(cur, dict):
        cur[last] = value
    else:
        return False
    return True


# 这些标题说明官网没给系列名，只是"产品中心"之类的栏目名——那种情况才让模型起标题
GENERIC_HEADINGS = ("明星产品", "产品中心", "产品展示", "全部产品", "产品", "products", "全部")


def merge_products(scraped_pages: list[dict], payload: dict) -> list[dict]:
    """产品页标题：**官网的系列名优先**，模型只做兜底。

    产品名和图片一律用抓取结果——那是官网的成对关系。
    标题也一样：官网的系列名（"高山山参系列"）是品牌自己的命名，
    比模型改写的（"延时系列"）准确。只有当官网没给出系列名、
    标题是"产品中心"这类栏目名时，才用模型起的标题。
    """
    ai_pages = ((payload.get("products") or {}).get("pages")) or []
    out: list[dict] = []
    for i, page in enumerate(scraped_pages):
        heading = (page.get("heading") or "").strip()
        generic = (not heading) or any(g in heading for g in GENERIC_HEADINGS)
        if generic and i < len(ai_pages):
            candidate = (ai_pages[i].get("heading") or "").strip()
            if candidate and count_chars(candidate) <= 14:
                heading = candidate
        out.append({"heading": heading or "明星产品", "items": page.get("items") or []})
    return out


def compose(
    client: AIClient,
    cfg: Config,
    *,
    brand_hint: str,
    sources: list[dict],
    scraped_pages: list[dict],
    product_pages: int,
) -> dict:
    """产出 content 的文案部分。

    返回 {"payload", "validation", "over_budget", "repairs"}；payload 里已经
    带上了经校验的来源 URL。
    """
    product_items = [it for p in scraped_pages for it in (p.get("items") or [])]
    budgets = dict(cfg.copy_budget or {})

    payload = client.chat_json(
        compose_prompt(brand_hint, sources, product_items, product_pages, budgets),
        stage="compose",
        # 这个模型是推理型的：思考也吃 token。给 8000 会被截断在 timeline 中途，
        # 所以留足余量——截断的代价是一次白花钱的调用加上一段难查的报错。
        max_tokens=20000,
        temperature=0.4,
    )

    allowed = {i: s["url"] for i, s in enumerate(sources)}
    validation = validate_sources(payload, allowed, known_urls=set(allowed.values()))

    # 超字数的字段逐个回炉。带"超了多少"去重写，而不是缩字号。
    over = validate_budgets(payload, budgets)
    repairs: list[dict] = []
    for item in over[:8]:
        try:
            fixed = client.chat_json(
                repair_prompt(item["path"], item["text"], item["limit"],
                              f"不超过 {item['limit']} 字"),
                stage=f"repair:{item['path']}",
                max_tokens=2000,
                temperature=0.2,
            )
        except Exception as exc:  # 回炉失败不该让整轮白跑
            repairs.append({**item, "repaired": False, "error": str(exc)[:120]})
            continue
        new_text = (fixed.get("text") or "").strip()
        applied = bool(new_text) and _set_path(payload, item["path"], new_text)
        repairs.append({
            **item, "repaired": applied,
            "new_chars": count_chars(new_text) if new_text else None,
        })

    payload["products"] = {"pages": merge_products(scraped_pages, payload)}
    return {
        "payload": payload,
        "validation": validation.as_dict(),
        "over_budget": over,
        "repairs": repairs,
        "sources": sources,
    }


def to_content(payload: dict, plan: dict) -> dict:
    """合成最终的 content 结构（文案来自模型，产品来自抓取，图片来自 plan）。"""
    brand = dict(plan.get("brand") or {})
    brand.update({k: v for k, v in (payload.get("brand") or {}).items() if v})

    timeline = payload.get("timeline") or {"heading": "发展历程", "nodes": []}
    nodes = []
    for i, node in enumerate(timeline.get("nodes") or []):
        nodes.append({
            "year": node.get("year") or "",
            "title": node.get("title") or "",
            "desc": node.get("desc") or "",
            "sources": node.get("sources") or [],
            # 时间轴图仍然挂给抓取阶段选中的那张图
            "image": "timeline_1" if i == 1 else None,
        })
    timeline = {"heading": timeline.get("heading") or "发展历程", "nodes": nodes}

    return {
        "brand": brand,
        "story": payload.get("story") or {"heading": "品牌大事件", "text": ""},
        "timeline": timeline,
        "products": payload.get("products") or {"pages": []},
        "meta": dict(plan.get("meta") or {}),
        "facts": payload.get("facts") or [],
        "unsourced_or_weak": payload.get("unsourced_or_weak") or [],
    }


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)
