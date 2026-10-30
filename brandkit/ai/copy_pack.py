"""小红书发布文案：标题 / 正文 / 话题标签 / 互动引导。

规格定死而不是"写得好一点"，因为死规格才能批量对比、批量改，
也才能当成给模型的契约来校验。
"""

from __future__ import annotations

from pathlib import Path

from .client import AIClient
from .prompts import copy_pack_prompt
from .sources import count_chars
from ..text import sanitize

TITLE_LIMIT = 20
BODY_RANGE = (300, 600)
TAG_RANGE = (5, 8)


def make_copy_pack(
    client: AIClient,
    *,
    brand: str,
    story: str,
    timeline: list[dict],
    products: list[str],
) -> dict:
    """产出发布文案。规格只校验不静默改——超了就在返回值里标出来。"""
    payload = client.chat_json(
        copy_pack_prompt(brand, story, timeline, products),
        stage="copy_pack",
        max_tokens=3000,
        temperature=0.6,
    )
    title = (payload.get("title") or "").strip()
    body = (payload.get("body") or "").strip()
    tags = [t.strip().lstrip("#") for t in (payload.get("tags") or []) if str(t).strip()]

    problems = []
    if count_chars(title) > TITLE_LIMIT:
        problems.append(f"标题 {count_chars(title)} 字，超过 {TITLE_LIMIT}")
    nb = count_chars(body)
    if not BODY_RANGE[0] <= nb <= BODY_RANGE[1]:
        problems.append(f"正文 {nb} 字，不在 {BODY_RANGE[0]}-{BODY_RANGE[1]} 之间")
    if not TAG_RANGE[0] <= len(tags) <= TAG_RANGE[1]:
        problems.append(f"标签 {len(tags)} 个，不在 {TAG_RANGE[0]}-{TAG_RANGE[1]} 之间")

    return sanitize({
        "title": title,
        "body": body,
        "tags": tags,
        "closing": (payload.get("closing") or "").strip(),
        "plain": (payload.get("plain") or "").strip(),
        "problems": problems,
    })


def render_markdown(pack: dict, brand: str) -> str:
    tags = " ".join(f"#{t}" for t in pack.get("tags") or [])
    lines = [
        f"# {brand} · 小红书发布文案",
        "",
        "## 标题",
        pack.get("title") or "",
        "",
        "## 正文",
        pack.get("body") or "",
        "",
        pack.get("closing") or "",
        "",
        "## 话题标签",
        tags,
        "",
        "## 纯文本版（去 emoji，便于复制）",
        "```",
        pack.get("plain") or "",
        "```",
        "",
    ]
    if pack.get("problems"):
        lines += ["## 规格提示（未自动修改）", *[f"- {p}" for p in pack["problems"]], ""]
    return "\n".join(lines)


def save_markdown(pack: dict, brand: str, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_markdown(pack, brand), encoding="utf-8")
    return path
