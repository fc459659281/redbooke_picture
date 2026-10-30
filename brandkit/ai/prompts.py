"""提示词。

三条硬约束写在这里，不靠模型自觉：
  1. **引用 URL 只能从给定的来源里选**。模型自己去补 URL 的话，会产出看起来很像
     真链接的假链接——那比没有链接危险得多。代码会校验，不在白名单里的来源直接作废。
  2. **字数预算是有上限的**。版面是 600x800 的定尺，写超了会顶破版式，
     而我们的处理方式是回炉重写，不是缩字号。
  3. **不写极限词和功效宣称**。这类词在小红书会被限流，也会被品牌方投诉。
"""

from __future__ import annotations

import json


def _budget_text(budgets: dict, extra: dict | None = None) -> str:
    b = dict(budgets or {})
    if extra:
        b.update(extra)
    lines = []
    if "story_text" in b:
        lo, hi = b["story_text"]
        lines.append(f"  - story.text 品牌大事件正文：{lo}-{hi} 字")
    if "timeline_desc" in b:
        lo, hi = b["timeline_desc"]
        lines.append(f"  - 每个时间轴节点的 desc：{lo}-{hi} 字")
    if "timeline_title" in b:
        lines.append(f"  - 每个时间轴节点的 title：不超过 {b['timeline_title']} 字")
    if "product_name" in b:
        lines.append(f"  - 产品名：不超过 {b['product_name']} 字")
    if "cover_label" in b:
        lines.append(f"  - brand.cover_label 封面类目标签：不超过 {b['cover_label']} 字")
    return "\n".join(lines)


BANNED_STYLE = """写作红线（违反即需重写）：
- 不出现极限词：最、第一、唯一、首个、顶级、国家级、绝无仅有、史无前例、销量第一
- 不做功效宣称：美白、祛斑、抗衰、修复、治疗、根治、消炎、抗敏
- 不写"不是……而是……"这类翻案句式
- 不用营销黑话：赋能、闭环、抓手、心智、打法、颗粒度
- 中文标点，句子短，像人在讲事，不像广告"""


def disambiguate_prompt(brand: str, category: str = "") -> list[dict]:
    """品牌名有歧义时先给候选（"谷雨"是节气，"苹果"是水果）。"""
    cat = f"（用户给的品类线索：{category}）" if category else ""
    system = "你是一个严谨的品牌资料整理员。只输出 JSON，不要任何解释文字。"
    user = f"""用户想做一个品牌的小红书科普图文，输入的品牌名是：「{brand}」{cat}

请列出这个品牌名最可能指向的 3-5 个候选品牌。要求：
- 每个候选给出官网域名（只写域名，不要编造完整路径）
- 按可能性从高到低排
- 如果只有一个合理解释，就只给一个
- uncertainty 字段说明你不确定的地方

输出 JSON：
{{"candidates": [
  {{"name": "品牌名", "category": "所属行业", "official_domain": "example.com",
    "why": "一句话说明为什么是它", "confidence": 0.9,
    "uncertainty": "不确定的点，没有就留空"}}
]}}"""
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def nav_classify_prompt(links: list[dict], roles: list[str]) -> list[dict]:
    """规则版导航归类失败时，让模型看链接文字判断。"""
    slim = [{"text": l.get("text", ""), "href": l.get("href", "")}
            for l in links[:80] if l.get("same_site")]
    system = "你在帮一个网页抓取程序判断官网导航结构。只输出 JSON。"
    user = f"""这是一个品牌官网的导航链接列表：

{json.dumps(slim, ensure_ascii=False, indent=1)}

请判断哪些链接对应下面这些栏目。找不到的栏目就留空字符串，**不要猜**。

栏目：{json.dumps(roles, ensure_ascii=False)}

输出 JSON：
{{"roles": {{"品牌故事": "href 或空字符串", "品牌历程": "...", "品牌荣誉": "...",
  "产品系列": "...", "联系": "..."}},
 "confidence": 0.8}}"""
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def compose_prompt(
    brand_hint: str,
    sources: list[dict],
    product_items: list[dict],
    product_pages: int,
    budgets: dict,
) -> list[dict]:
    """一次调用产出所有文案与结构。

    sources 里每条都带真实 URL；模型只能引用这些 URL。
    """
    src_block = []
    for i, s in enumerate(sources):
        src_block.append(
            f"[{i}] 栏目={s.get('role')}  URL={s.get('url')}\n标题：{s.get('title')}\n"
            f"正文：\n{s.get('text', '')[:5000]}"
        )
    sources_text = "\n\n---\n\n".join(src_block)

    products_text = "\n".join(
        f"  - {p.get('name')}" for p in product_items[:20]
    ) or "（官网没抓到明确的产品名，products 可留空）"

    system = (
        "你是给小红书品牌科普图文稿写内容的人。你只能依据给定的网页正文写，"
        "不许补充任何正文里没有的信息。只输出 JSON，不要解释。"
    )
    user = f"""品牌线索：{brand_hint}

以下是官网抓到的页面正文，每条前面有编号和真实 URL。**你的所有事实都必须来自这些正文**，
并注明用了哪条的编号。

{sources_text}

官网产品系列页上列出的产品名：
{products_text}

请产出这份图文的全部内容。硬性要求：

字数上限（写超了会顶破 600x800 的版式，必须遵守）：
{_budget_text(budgets)}

{BANNED_STYLE}

事实规则：
- 每个事实性表述都要挂 sources 编号；没有正文支撑的内容一律不写
- 数字类信息（营收、规模、市占率、时间）必须有正文明确写出，没有就别写；
  数字类事实要标 "numeric": true，且**至少要两个不同来源编号**，只有一个就别写进成品
- facts 数组最多 10 条，只留最重要的
- 时间轴只保留**正文里明确写出年份**的事件，最多 4 个节点；确证不了就少写（3 个也行）。
  year 必须是 "1954年" 这样的真实年份，**不许写 "—"、"未知"、"暂无"、"—年" 或空字符串**；
  正文里没有年份的事件，宁可不要放进时间轴，也不要编一个年份或占位符
- 产品页标题用官网的系列名，最多 4 个字

输出要紧凑——只输出 JSON，不要任何解释、不要重复正文原文。

输出 JSON：
{{
  "brand": {{"name": "品牌名", "name_en": "英文名或空", "cover_label": "类目标签（如 国货之光/国际大牌/新锐黑马/低调奢牌，可自创但不超过字数上限）"}},
  "story": {{"heading": "品牌大事件", "text": "正文", "sources": [0, 2]}},
  "timeline": {{"heading": "发展历程", "nodes": [
     {{"year": "2016年", "title": "品牌创立", "desc": "描述", "sources": [0]}}
  ]}},
  "products": {{"pages": [
     {{"heading": "官网系列名", "item_names": ["产品名1", "产品名2"]}}
  ]}},
  "facts": [
     {{"claim": "一句话事实", "sources": [0], "numeric": false}}
  ],
  "unsourced_or_weak": ["想写但正文里没支撑的点，写给用户看"]
}}"""
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def repair_prompt(field: str, current: str, limit: int, budget_note: str) -> list[dict]:
    """版面顶破了就带着"超了多少"回炉，而不是缩字号。"""
    system = "你在做文字精简。只输出 JSON。"
    user = f"""下面这段文字超出版面容量，需要重写。

字段：{field}
当前内容（{len(current)} 字）：
{current}

限制：{budget_note}
当前大约超出 {max(0, len(current) - limit)} 字。

要求：
- 压到限制以内
- 保留最关键的信息，删掉修饰和重复
- 不新增原文没有的信息
- {BANNED_STYLE.splitlines()[0]}

输出 JSON：{{"text": "改写后的文字"}}"""
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def brand_color_prompt(brand: str) -> list[dict]:
    """品牌主色的模型兜底：logo 是黑白字标、素材里取不出色相时才问。"""
    system = "你在整理品牌视觉资料。只输出 JSON，不要任何解释。"
    user = f"""品牌：{brand}

这个品牌官方视觉里最有辨识度的主色（logo、主视觉里反复出现的那一个）。

要求：
- 只在**确实知道**这个品牌时回答，颜色必须是它官方主视觉真的在用的色，不是"品类常见的颜色"
- 不确定就让 color 为 null —— 猜错会直接把整份图文的底色带偏
- 只给一个颜色，格式 #RRGGBB

输出 JSON：{{"color": "#RRGGBB 或 null", "confidence": "high|low"}}"""
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def copy_pack_prompt(brand: str, story: str, timeline: list[dict], products: list[str]) -> list[dict]:
    """小红书发布用的标题/正文/话题标签。"""
    system = "你在写小红书发布文案。只输出 JSON。"
    user = f"""给这个品牌科普图文配发布文案。

品牌：{brand}
品牌大事件：{story}
发展历程：{json.dumps([{ 'year': n.get('year'), 'title': n.get('title')} for n in timeline], ensure_ascii=False)}
产品：{json.dumps(products[:12], ensure_ascii=False)}

规格（严格遵守）：
- title：不超过 20 字，带钩子，能让人想点开
- body：300-600 字，分段，每段 2-4 行，适度使用 emoji（不要每行都加）
- tags：5-8 个，包含品牌名、品类词、泛流量词
- closing：一句互动引导（不超过 20 字）
- 结尾另给一个 200 字以内的纯文本版（把 emoji 和换行去掉，便于复制）

{BANNED_STYLE}

输出 JSON：{{"title": "", "body": "", "tags": [], "closing": "", "plain": ""}}"""
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def vision_match_prompt(products: list[str]) -> list[dict]:
    """产品图 ↔ 产品名 配对。全流程唯一使用视觉模型的地方。"""
    system = "你在核对商品图与商品名的对应关系。只输出 JSON。"
    user = f"""下面按顺序给你一组商品图，以及官网列出的商品名。

商品名（按官网顺序）：
{json.dumps(products, ensure_ascii=False, indent=1)}

请判断每张图最可能对应哪个商品名。依据是产品包装上的文字、瓶型、品类特征。
如果某张图看不出是哪件商品，对应值给 null——**不确定就给 null，不要硬猜**。

输出 JSON：
{{"matches": [{{"index": 0, "name": "商品名或 null", "confidence": 0.8,
   "reason": "看图判断的依据一句话"}}]}}"""
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]
