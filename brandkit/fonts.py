"""字体本地化。

为什么必须做：模板原先从第三方镜像拉字体，镜像挂掉时**不会报错**，只会静默退化成
系统黑体——这套设计的观感几乎全押在 Noto Serif SC 的标题上。而且字体不确定时，
像素回归全是噪声。

CJK 字体在 Google Fonts 上按 unicode-range 切成几百个 woff2 分片。这里全部下载并
保留 unicode-range，浏览器只会加载当前页面真正用到的那几片。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import httpx

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)
FONT_CSS_URL = "https://fonts.googleapis.com/css2"

_URL_RE = re.compile(r"url\((https://fonts\.gstatic\.com/[^)]+\.woff2)\)")


def font_css_url(families: list[str]) -> str:
    parts = []
    for fam in families:
        name, _, weights = fam.partition(":")
        parts.append(f"family={name.strip().replace(' ', '+')}:{weights}")
    return f"{FONT_CSS_URL}?{'&'.join(parts)}&display=swap"


def _local_name(url: str) -> str:
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    return f"{digest}.woff2"


def localize_fonts(families: list[str], out_dir: str | Path, *, force: bool = False) -> Path:
    """下载字体分片、生成本地 CSS。返回 CSS 路径。

    幂等：分片已在本地且大小合理时跳过下载。
    """
    out_dir = Path(out_dir)
    files_dir = out_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    css_path = out_dir / "fonts.css"

    url = font_css_url(families)
    with httpx.Client(timeout=60.0, follow_redirects=True, headers={"User-Agent": UA}) as client:
        resp = client.get(url)
        resp.raise_for_status()
        css = resp.text

        urls = sorted(set(_URL_RE.findall(css)))
        if not urls:
            raise RuntimeError(
                "字体 CSS 里没有找到 woff2 链接——Google Fonts 可能改了响应格式。"
                f"（CSS 长度 {len(css)}）"
            )

        downloaded = skipped = failed = 0
        replace: dict[str, str] = {}
        for remote in urls:
            local = files_dir / _local_name(remote)
            if local.exists() and local.stat().st_size > 512 and not force:
                skipped += 1
            else:
                try:
                    data = client.get(remote).content
                    if len(data) < 512:
                        raise ValueError(f"分片过小 ({len(data)}B)")
                    local.write_bytes(data)
                    downloaded += 1
                except Exception as exc:
                    failed += 1
                    print(f"  ! 字体分片下载失败 {local.name}: {exc}")
                    continue
            replace[remote] = f"files/{local.name}"

    # 把远程 URL 换成相对 CSS 文件的路径
    for remote, rel in replace.items():
        css = css.replace(remote, rel)

    header = (
        "/* 由 brandkit.fonts 生成，请勿手改。\n"
        f"   来源: {url}\n"
        f"   分片: {len(urls)} 个（新下载 {downloaded} / 已存在 {skipped} / 失败 {failed}）\n"
        "   保留 unicode-range，浏览器只加载用到的分片。 */\n"
    )
    css_path.write_text(header + css, encoding="utf-8")

    if failed:
        raise RuntimeError(f"{failed} 个字体分片下载失败，字体不完整会导致渲染不确定，请重试。")
    print(f"字体本地化完成: {css_path}（分片 {len(urls)}，新下载 {downloaded}）")
    return css_path


if __name__ == "__main__":  # pragma: no cover - 手动执行入口
    from .config import load_config

    cfg = load_config()
    localize_fonts(list(cfg.fonts.families), cfg.path(cfg.fonts.dir))
