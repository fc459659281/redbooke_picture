"""来源与预算的校验。

**模型的输出必须过这里**，因为提示词里的约束只是"请求"，不是"保证"：

  * 模型会顺手补一个看起来很像真的 URL。凡是不在抓取白名单里的来源一律作废，
    并且把该条事实标成"无来源"——没来源的事实不许进成品。
  * 模型会写超字数。超了的字段要回炉，而不是靠缩小字号掩盖。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# 中文按字数算；英文/数字按 0.5 字算，避免"iPhone 15 Pro"占掉 13 个字
_CJK = re.compile(r"[㐀-䶿一-鿿぀-ヿ＀-￯]")


def count_chars(text: str) -> int:
    """按中文习惯计字数。"""
    text = text or ""
    cjk = len(_CJK.findall(text))
    other = len(re.sub(_CJK, "", text).replace(" ", ""))
    return cjk + round(other * 0.5)


@dataclass
class Validation:
    ok: bool = True
    problems: list[str] = field(default_factory=list)
    fixed: list[str] = field(default_factory=list)

    def add(self, msg: str) -> None:
        self.ok = False
        self.problems.append(msg)

    def note(self, msg: str) -> None:
        self.fixed.append(msg)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "problems": self.problems, "fixed": self.fixed}


def validate_sources(
    payload: dict,
    allowed_urls: dict[int, str],
    *,
    known_urls: set[str],
) -> Validation:
    """把每个来源编号映射回真实 URL，并剔除白名单外的。

    allowed_urls: {编号: 抓取时记录的真实 URL}
    known_urls:   所有抓取过的 URL（用来识别模型自己编的）
    """
    v = Validation()
    numeric_need = 2

    for fact in payload.get("facts") or []:
        idxs = fact.get("sources") or []
        urls = []
        for i in idxs:
            if isinstance(i, int) and i in allowed_urls:
                urls.append(allowed_urls[i])
            else:
                v.add(f"事实「{str(fact.get('claim'))[:24]}」引用了不存在的来源编号 {i!r}")
        # 模型直接塞 URL 的情况
        for raw in fact.get("urls") or []:
            if raw in known_urls:
                urls.append(raw)
            else:
                v.add(f"事实「{str(fact.get('claim'))[:24]}」带了一个非抓取来源的 URL：{str(raw)[:60]}")
        fact["source_urls"] = sorted(set(urls))
        fact["sourced"] = bool(urls)
        if fact.get("numeric") and len(set(urls)) < numeric_need:
            fact["sourced"] = False
            v.note(
                f"数字类事实「{str(fact.get('claim'))[:20]}」只有 {len(set(urls))} 个来源，"
                f"不足 {numeric_need} 个，已标为待核实、不进成品"
            )
    return v


def validate_budgets(payload: dict, budgets: dict) -> list[dict]:
    """返回超出预算的字段清单，供回炉重写。"""
    over: list[dict] = []

    def check(path: str, text: str, key: str) -> None:
        if key not in budgets:
            return
        limit = budgets[key]
        if isinstance(limit, (list, tuple)):
            lo, hi = limit
            n = count_chars(text)
            if n > hi:
                over.append({"path": path, "chars": n, "limit": hi, "text": text})
            return
        n = count_chars(text)
        if n > int(limit):
            over.append({"path": path, "chars": n, "limit": int(limit), "text": text})

    check("story.text", ((payload.get("story") or {}).get("text") or ""), "story_text")
    for i, node in enumerate(((payload.get("timeline") or {}).get("nodes")) or []):
        check(f"timeline.nodes.{i}.title", node.get("title") or "", "timeline_title")
        check(f"timeline.nodes.{i}.desc", node.get("desc") or "", "timeline_desc")
    for i, page in enumerate(((payload.get("products") or {}).get("pages")) or []):
        check(f"products.pages.{i}.heading", page.get("heading") or "", "story_heading")
    check("brand.cover_label", ((payload.get("brand") or {}).get("cover_label") or ""), "cover_label")
    return over
