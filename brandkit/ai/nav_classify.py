"""导航归类的模型兜底。

规则版（关键词匹配链接文字）在中文官网上命中率已经很高——谷雨官网五个栏目
全部命中。但总会有站点用"认识我们""关于XX"这类不直白的写法，那时才叫模型。

只在规则版**有栏目没认出来**时才调用，省一次调用。
"""

from __future__ import annotations

from .client import AIClient
from .prompts import nav_classify_prompt

DEFAULT_ROLES = ["品牌故事", "品牌历程", "品牌荣誉", "产品系列", "联系"]


def classify_nav(client: AIClient, links: list[dict], roles: list[str] | None = None) -> dict:
    """让模型判断哪些链接对应哪些栏目。只返回它确有把握的。"""
    roles = roles or DEFAULT_ROLES
    payload = client.chat_json(
        nav_classify_prompt(links, roles),
        stage="nav_classify",
        max_tokens=2000,
        temperature=0.1,
    )
    found = payload.get("roles") or {}
    valid_hrefs = {l.get("href") for l in links}
    out: dict[str, str] = {}
    for role, href in found.items():
        # 模型可能给出列表里没出现过的 href——那是在编，直接丢掉
        if isinstance(href, str) and href in valid_hrefs:
            out[role] = href
    return out
