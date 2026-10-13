"""从现有 v2 模板（谷雨）抽取样式，生成 templates/v2.css。

做三件事：
  1. 摘掉 v1 遗留的死规则（观夏/YSL 的封面与品牌内核那一套）——留着的话，
     换主题色时会命中这些不生效的规则，查起来很费劲
  2. 把散落的品牌派生色字面量换成 CSS 变量，交给 brandkit.colors 按主题重算
  3. 清掉 `.box-4-3 img` 上的 `!important`——它盖掉了 P2 主视觉的 `contain`，
     导致那张图被裁 31%

一次性迁移工具：生成结果落盘后就是源文件了，不再每次跑。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SOURCE = ROOT / "小红书商业模板-谷雨品牌.html"
TARGET = ROOT / "templates" / "v2.css"

# v1 遗留 / v2 用不到的规则，整条摘除
DROP_SELECTORS = {
    ".tag-corner",
    ".cover-top-section",
    ".cover-quote",
    ".cover-quote::after",
    ".cover-center-visual",
    ".visual-card",
    ".visual-card img",
    ".cover-bottom-section",
    ".hook-title",
    ".author-sign",
    ".author-sign span",
    ".story-quote",
    ".core-grid",
    ".core-item",
    ".core-title",
    ".core-text",
    ".html2canvas-container",
}

# 品牌派生色 → 变量
LITERAL_SUBS = {
    "rgba(45, 90, 39, 0.15)": "var(--theme-a15)",
    "rgba(123, 168, 114, 0.15)": "var(--accent-a15)",
    "rgba(123, 168, 114, 0.4)": "var(--accent-a40)",
    "rgba(123, 168, 114, 0.5)": "var(--accent-a50)",
    "#8cc083": "var(--accent-hover)",
    "#edf4eb": "var(--tint)",
}

# 覆盖原 :root：只留与品牌无关的项；品牌色由渲染时注入
ROOT_BLOCK = """/* 字体与尺寸变量；品牌色在渲染时由 brandkit.colors 注入，见 card.html 内联 :root */
:root {
    --font-head: 'Noto Serif SC', serif;
    --font-body: 'Noto Sans SC', sans-serif;
    --toolbar-width: 70px;
}
"""

NEW_RULES = """
/* =========================================
   以下为 v2 生成器新增
   ========================================= */

/* 封面品牌名：原 v2 封面只有 logo 图，没有品牌名文字。
   遇到只有图形标志的品牌（或 logo 加载失败）时，读者不知道在认识谁。 */
.cover-brand-name {
    font-family: var(--font-head);
    font-size: 20px;
    font-weight: 600;
    color: var(--theme-color);
    letter-spacing: 6px;
    text-align: center;
    padding: 2px 40px 12px 40px;
    flex-shrink: 0;
}

/* 缺图占位：不是空白，而是写明这一格该放什么，便于人工补齐 */
.img-placeholder {
    width: 100%;
    height: 100%;
    min-height: 80px;
    display: flex;
    align-items: center;
    justify-content: center;
    text-align: center;
    padding: 8px;
    box-sizing: border-box;
    font-family: var(--font-body);
    font-size: 12px;
    line-height: 1.5;
    color: var(--accent-color);
    background: repeating-linear-gradient(
        45deg,
        var(--accent-a15),
        var(--accent-a15) 8px,
        transparent 8px,
        transparent 16px
    );
    border: 1px dashed var(--accent-a50);
    border-radius: 4px;
}

/* 弹性时间轴：3-4 个节点都要分布均匀 */
.history-container { justify-content: flex-start; }
.history-node:last-child { margin-bottom: 0; }
"""


def split_rules(css: str) -> tuple[str, list[str]]:
    """把平铺 CSS 拆成 (前导文本, [整条规则...])。"""
    rules: list[str] = []
    depth = 0
    buf = ""
    for ch in css:
        buf += ch
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                rules.append(buf)
                buf = ""
    return buf, rules


def selector_of(rule: str) -> str:
    """取规则的选择器，剥掉前置注释与空白。"""
    head = rule.split("{", 1)[0]
    head = re.sub(r"/\*.*?\*/", "", head, flags=re.S)
    head = re.sub(r"\s+", " ", head).strip()
    return head


def main() -> None:
    html = SOURCE.read_text(encoding="utf-8")
    m = re.search(r"<style>(.*?)</style>", html, re.S)
    if not m:
        raise SystemExit("源文件里找不到 <style> 块")
    css = m.group(1)

    tail, rules = split_rules(css)
    if tail.strip():
        raise SystemExit(f"解析后仍有未闭合内容: {tail[:80]!r}")

    kept: list[str] = []
    dropped: list[str] = []
    for rule in rules:
        sel = selector_of(rule)
        if sel in DROP_SELECTORS or sel == ":root":
            dropped.append(sel)
            continue
        body = rule
        for old, new in LITERAL_SUBS.items():
            body = body.replace(old, new)
        kept.append(body)

    out = ROOT_BLOCK + "".join(kept) + NEW_RULES

    # 清理：`.box-4-3 img` 上那个 !important
    before = out.count("!important")
    out = out.replace("object-fit: cover !important;", "object-fit: cover;")
    out = out.replace("padding: 0 !important;", "padding: 0;")
    after = out.count("!important")
    if after > 1:
        raise SystemExit(f"还剩 {after} 处 !important，超出预期（工具栏样式允许 1 处）")

    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(out, encoding="utf-8")

    print(f"生成 {TARGET.relative_to(ROOT)}  ({len(out)} 字符)")
    print(f"  保留规则 {len(kept)} 条，摘除 {len(dropped)} 条:")
    for s in dropped:
        print(f"    - {s}")
    print(f"  !important: {before} -> {after}")

    leftovers = [v for v in LITERAL_SUBS if v in out]
    if leftovers:
        raise SystemExit(f"这些字面量没换干净: {leftovers}")
    print("  品牌派生色字面量已全部换成变量")


if __name__ == "__main__":
    main()
