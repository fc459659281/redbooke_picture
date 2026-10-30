"""图片下载与本地化。

所有抓到的图**立刻落到本地**并在元数据里记下原始 URL。
原因很实际：现有四份手写模板里的图 100% 是外链，其中 YSL / 观夏走的是
`kimi-web-img.moonshot.cn/img/<域名>/<sha1>` 这种代理链接——原始地址已经
不可还原。链接一失效，历史成品会集体变成白图。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import urlparse

import httpx
from PIL import Image

from ..config import Config

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

SKIP_EXT = (".svg", ".gif", ".ico")


def _ext_of(url: str) -> str:
    path = urlparse(url).path.lower()
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".svg", ".avif"):
        if path.endswith(ext):
            return ext
    return ".jpg"


def _dest_name(url: str, prefix: str = "pool") -> str:
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}{_ext_of(url)}"


def _measure(record: dict, path: Path) -> None:
    """把下载后文件的真实像素写回记录。

    搜索结果里的尺寸并不可靠：Bing 的 murl 根本没带尺寸，百度给的是原图尺寸
    而我们从 replaceUrl 拿到的可能不是同一版。统一量一遍，比例/分辨率打分才有依据。
    """
    try:
        with Image.open(path) as im:
            record["w"], record["h"] = im.size
    except Exception:  # noqa: BLE001 - 量不出来不影响后续降级
        pass


def download_images(
    cfg: Config,
    run_dir: str | Path,
    entries: list[dict],
    *,
    prefix: str = "pool",
    limit: int | None = None,
    referer: str | None = None,
    progress=None,
) -> list[dict]:
    """下载一组图片。返回带 local 路径与原始 URL 的记录。

    单张失败不中断整批——官网图有防盗链、有 404，是常态。
    """
    run_dir = Path(run_dir)
    dest_dir = run_dir / "images" / "pool"
    dest_dir.mkdir(parents=True, exist_ok=True)

    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer

    out: list[dict] = []
    todo = entries[:limit] if limit else entries
    with httpx.Client(timeout=40, follow_redirects=True, headers=headers) as client:
        for i, entry in enumerate(todo, start=1):
            url = entry.get("src") or ""
            if not url or url.lower().split("?")[0].endswith(SKIP_EXT):
                continue
            dest = dest_dir / _dest_name(url, prefix)
            record = {**entry, "local": None, "error": None}
            if dest.exists() and dest.stat().st_size > 1024:
                record["local"] = str(dest)
                _measure(record, dest)
                out.append(record)
                continue
            try:
                resp = client.get(url)
                resp.raise_for_status()
                if len(resp.content) < 1024:
                    raise ValueError(f"内容过小 {len(resp.content)}B")
                dest.write_bytes(resp.content)
                record["local"] = str(dest)
                _measure(record, dest)
            except Exception as exc:
                record["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
            out.append(record)
            if progress and i % 5 == 0:
                progress(i, len(todo))

    ok = sum(1 for r in out if r["local"])
    print(f"  图片下载: {ok}/{len(todo)} 成功")
    return out


def save_pool(run_dir: str | Path, records: list[dict]) -> Path:
    out = Path(run_dir) / "images" / "pool.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def load_pool(run_dir: str | Path) -> list[dict]:
    path = Path(run_dir) / "images" / "pool.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))
