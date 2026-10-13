"""产品图 ↔ 产品名 配对（视觉模型）。

**全流程唯一破例使用第二个模型的地方。** 理由是代价不对等：
  * 视觉模型能读包装上的文字，一张图一次判断，把 12 次人眼比对压成"扫一眼确认"
  * 但这一步之外，其他环节用通用模型完全够，没必要为"统一"牺牲这里的准确度

默认可以被 `config.ai.vision_matcher: false` 关掉，关掉后退回启发式 + 全人工。
"""

from __future__ import annotations

import base64
import mimetypes
from pathlib import Path

from ..config import Config
from .client import AIClient, AIError
from .prompts import vision_match_prompt


def _data_url(path: str | Path) -> str:
    path = Path(path)
    mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def match_products(
    client: AIClient,
    cfg: Config,
    *,
    items: list[dict],
    batch_size: int = 6,
) -> dict:
    """给一组产品项核对名称。

    items: [{"name": 官网给的名字, "local": 本地图片路径}, ...]
    返回 {"matches": [...], "changed": [...], "unresolved": [...]}

    不确定的一律留 null 而不是硬猜——猜错了比自己确认更贵。
    """
    if not cfg.ai.vision_matcher:
        return {"matches": [], "changed": [], "unresolved": [],
                "skipped": "vision_matcher 已关闭，退回启发式配对（用官网 alt）"}

    names = [it.get("name") or "" for it in items]
    matches: list[dict] = []
    changed: list[dict] = []
    unresolved: list[dict] = []

    for start in range(0, len(items), batch_size):
        chunk = items[start : start + batch_size]
        images = [_data_url(it["local"]) for it in chunk if it.get("local")]
        if len(images) != len(chunk):
            unresolved += [{"index": start + i, "name": it.get("name"),
                            "why": "本地没有图片文件"} for i, it in enumerate(chunk)
                           if not it.get("local")]
            continue
        try:
            # 只把这批的商品名给模型——给全量的话，它会把图匹配到不在本批里的名字上
            payload = client.vision_json(
                vision_match_prompt([it.get("name") or "" for it in chunk])[1]["content"],
                images,
                model=str(cfg.ai.vision_model),
                stage="vision_match",
                max_tokens=2000,
                temperature=0.1,
            )
        except AIError as exc:
            unresolved += [{"index": start + i, "name": it.get("name"),
                            "why": f"视觉模型不可用：{str(exc)[:80]}"}
                           for i, it in enumerate(chunk)]
            continue

        for m in payload.get("matches") or []:
            local_i = m.get("index")
            if not isinstance(local_i, int) or not 0 <= local_i < len(chunk):
                continue
            global_i = start + local_i
            official = chunk[local_i].get("name")
            guessed = (m.get("name") or "").strip() or None
            entry = {
                "index": global_i,
                "official_name": official,
                "vision_name": guessed,
                "confidence": m.get("confidence"),
                "reason": (m.get("reason") or "").strip(),
            }
            matches.append(entry)
            if guessed is None:
                unresolved.append({"index": global_i, "name": official,
                                   "why": "模型看不出是哪件商品"})
            elif guessed != official:
                changed.append(entry)

    return {"matches": matches, "changed": changed, "unresolved": unresolved}
