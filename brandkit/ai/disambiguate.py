"""品牌消歧。

"谷雨"是节气也是品牌，"苹果"是水果也是公司。品牌认错了，后面 17 张图
和整篇文案全废，所以这一步必须让人点一下再往下走。
"""

from __future__ import annotations

from .client import AIClient
from .prompts import disambiguate_prompt


def disambiguate(client: AIClient, brand: str, category: str = "") -> list[dict]:
    """返回候选品牌列表，按可能性排序。每个候选带官网域名与不确定点。"""
    payload = client.chat_json(
        disambiguate_prompt(brand, category),
        stage="disambiguate",
        max_tokens=2000,
        temperature=0.2,
    )
    candidates = payload.get("candidates") or []
    out = []
    for c in candidates:
        domain = (c.get("official_domain") or "").strip()
        domain = domain.replace("https://", "").replace("http://", "").strip("/")
        out.append({
            "name": (c.get("name") or brand).strip(),
            "category": (c.get("category") or "").strip(),
            "official_domain": domain,
            "official_url": f"https://{domain}" if domain else "",
            "why": (c.get("why") or "").strip(),
            "confidence": c.get("confidence"),
            "uncertainty": (c.get("uncertainty") or "").strip(),
        })
    return out
