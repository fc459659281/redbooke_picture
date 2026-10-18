"""图片搜索：补官网给不出的槽位。

官网**通常没有**代言人那种极竖人像，也不一定有 3:4 的品牌形象大片。这两个槽如果
硬用官网素材，结果是"裁掉三成之后一张没有主体的特写"——比留白更难看。

所以这类槽走图片搜索：给出候选，由人点选。**不自动选定**，因为搜索结果的
相关性远不如官网自己的素材可控，而且涉及艺人肖像，需要人判断。

已实测可达：
  * 百度图片 JSON 接口，返回 `thumbURL`（约 500px）
  * Bing 图片 async 接口，HTML 里含 `murl`（原图地址）
"""

from __future__ import annotations

import html
import json
import re
from urllib.parse import quote

import httpx

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

# 搜索到的图不适合当"品牌官方素材"，只做人工挑选的候选
MURL_RE = re.compile(r'murl&quot;:&quot;(.*?)&quot;', re.S)
THUMB_RE = re.compile(r'"thumbURL":"(.*?)"')


def bing_images(query: str, limit: int = 20, timeout: float = 20.0) -> list[dict]:
    url = f"https://www.bing.com/images/async?q={quote(query)}&first=1&count={limit}"
    try:
        r = httpx.get(url, headers={"User-Agent": UA}, timeout=timeout, follow_redirects=True)
        r.raise_for_status()
    except Exception as exc:
        return [{"error": f"Bing 图片搜索失败：{type(exc).__name__} {str(exc)[:80]}"}]
    seen, out = set(), []
    for raw in MURL_RE.findall(r.text):
        src = html.unescape(raw).replace("\\/", "/")
        if not src.startswith("http") or src in seen:
            continue
        seen.add(src)
        out.append({"src": src, "alt": query, "w": 0, "h": 0, "engine": "bing"})
        if len(out) >= limit:
            break
    return out


def baidu_images(query: str, limit: int = 20, timeout: float = 20.0) -> list[dict]:
    url = (
        "https://image.baidu.com/search/acjson"
        f"?tn=resultjson_com&logid=1&ipn=rj&ct=201326592&fp=result&word={quote(query)}"
        f"&pn=0&rn={limit}"
    )
    headers = {"User-Agent": UA, "Referer": "https://image.baidu.com/"}
    try:
        r = httpx.get(url, headers=headers, timeout=timeout, follow_redirects=True)
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        return [{"error": f"百度图片搜索失败：{type(exc).__name__} {str(exc)[:80]}"}]

    seen, out = set(), []
    for item in data.get("data") or []:
        if not isinstance(item, dict):
            continue
        src = item.get("middleURL") or item.get("thumbURL")
        if not src or src in seen:
            continue
        seen.add(src)
        out.append({
            "src": src, "alt": query,
            "w": int(item.get("width") or 0), "h": int(item.get("height") or 0),
            "engine": "baidu", "from_site": item.get("fromPageTitleEnc") or "",
        })
        if len(out) >= limit:
            break
    return out


def search_images(query: str, limit: int = 20, engines: tuple[str, ...] = ("baidu", "bing")) -> list[dict]:
    """两个引擎都查，合并去重，丢掉报错和过小的结果。"""
    out: list[dict] = []
    errors: list[str] = []
    seen: set[str] = set()
    for engine in engines:
        fn = {"baidu": baidu_images, "bing": bing_images}.get(engine)
        if fn is None:
            continue
        for item in fn(query, limit):
            if "error" in item:
                errors.append(item["error"])
                continue
            key = item["src"].split("?")[0]
            if key in seen:
                continue
            seen.add(key)
            out.append(item)
    if not out and errors:
        return [{"error": "; ".join(errors)}]
    return out


# 每个槽位搜什么词。用品牌名 + 人物/形象线索。
#
# 代言人那两个槽刻意要**干净人像**：以前第二个词写的是"代言人 海报"，
# 等于直接点名要海报——返回的全是带大字标题、京东角标、二维码的营销 KV。
# 改成"写真 / 高清"这类偏向人像本身的词。真正的兜底是打分里的
# prefer_clean（见 assign.SLOT_HINTS），因为搜索总会混进海报。
SLOT_QUERIES: dict[str, list[str]] = {
    "cover_hero_1": ["{brand} 品牌代言人 写真", "{brand} 代言人 高清"],
    "cover_hero_2": ["{brand} 全球代言人 写真", "{brand} 品牌大使 高清"],
    "story_hero": ["{brand} 品牌形象", "{brand} 品牌大片"],
    "timeline_1": ["{brand} 品牌活动 现场", "{brand} 发布会"],
}


def queries_for(slot_id: str, brand: str) -> list[str]:
    return [q.format(brand=brand) for q in SLOT_QUERIES.get(slot_id, [])]
