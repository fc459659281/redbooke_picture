"""成品文本口径：不在卡片上出现角括号「」。

品牌官网喜欢用角括号标产品昵称（「双萃精华露」娇韵诗双萃焕活修护精华露），
放到科普图文里像是在引用别处的标题，而且和标题的排版不搭。
统一去掉括号本身、保留里面的字——「油皮双萃」→ 油皮双萃。

只处理角括号（「」『』）；【】是有语义的标签（`assign.display_name` 用它区分
营销词和产品昵称），不在这一层动。
"""

from __future__ import annotations

CORNER_BRACKETS = str.maketrans({ch: None for ch in "「」『』"})


def strip_corner_brackets(text: str) -> str:
    return text.translate(CORNER_BRACKETS) if isinstance(text, str) else text


def sanitize(obj):
    """递归去掉 content / payload 里所有字符串的角括号（字典键不动）。"""
    if isinstance(obj, str):
        return strip_corner_brackets(obj)
    if isinstance(obj, list):
        return [sanitize(item) for item in obj]
    if isinstance(obj, dict):
        return {key: sanitize(value) for key, value in obj.items()}
    return obj
