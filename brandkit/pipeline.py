"""编排：content.json + 图片 → card.html → PNG + 实测报告。

引擎的对外入口。工作台、命令行、将来的批量循环都只调这里。
"""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

from PIL import Image

from .config import Config, load_config
from .imageops import prepare_slot_image
from .palette import apply as apply_palette
from .render import render_card, capture
from .slots import Slot, build_slots, slots_for_content, total_pages
from .text import sanitize

_UNSAFE = re.compile(r'[\\/:*?"<>|\s]+')


def safe_name(name: str) -> str:
    """品牌名转成能当文件夹/文件名用的形式。"""
    cleaned = _UNSAFE.sub("_", name.strip())
    return cleaned or "brand"


def new_run_dir(cfg: Config, brand: str) -> Path:
    """每次生成一个独立目录，可局部重跑、可回退。"""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    run_dir = cfg.runs_dir / f"{safe_name(brand)}_{stamp}"
    (run_dir / "images").mkdir(parents=True, exist_ok=True)
    (run_dir / "output").mkdir(parents=True, exist_ok=True)
    return run_dir


def split_run_name(name: str) -> tuple[str, str]:
    """`<品牌>_<YYYYMMDD>_<HHMMSS>` → (品牌, 时间戳)。

    品牌名自己可能带下划线（safe_name 只清 `\\/:*?"<>|` 和空白），所以从右边切两刀，
    不是从左。不符合命名规范的（比如 CLI 传了 --run-dir foo）回落 `(name, "")`。
    """
    parts = name.rsplit("_", 2)
    if (len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit()
            and len(parts[1]) == 8 and len(parts[2]) == 6):
        return parts[0], f"{parts[1]}_{parts[2]}"
    return name, ""


# 一个 run 目录里"什么算做完了"。前 5 个是工作台 has.* 的既有语义，不能动；
# 后 3 个只为取 mtime。
ARTIFACT_FILES = {
    "plan": "plan.json",
    "content": "content.json",
    "card": "card.html",
    "png": "output/page_01.png",
    "copy": "copy.md",
    "crawl": "crawl.json",
    "report": "report.json",
    "compliance": "compliance.json",
}


def run_artifacts(run_dir: Path) -> dict:
    """一次 stat 出 run 的完成度。不读内容、不解析 JSON。

    工作台每 1.2 秒查一次状态，所以这里只 stat 是刻意的。updated_at 取所有产物的
    mtime 最大值——任务列表按它排序，刚编辑过的（自动暂存会刷新 content.json）
    自然排到最前面，"我上次弄的是哪个"这个问题就有答案了。
    """
    has: dict[str, bool] = {}
    at: dict[str, float | None] = {}
    for key, rel in ARTIFACT_FILES.items():
        try:
            mtime = (run_dir / rel).stat().st_mtime
        except OSError:
            has[key], at[key] = False, None
        else:
            has[key], at[key] = True, mtime
    stamps = [v for v in at.values() if v]
    return {"has": has, "at": at, "updated_at": max(stamps) if stamps else None}


def _list_index(seq: list, key: str) -> int | None:
    """路径段当 list 下标解。非数字或越界一律 None。

    越界不是假想：content.json 会被渲染按请求时刻的快照回写成更短的 list，
    而已经加载在 iframe 里的旧 card.html 会继续发来已经不存在的下标。
    """
    if not key.lstrip("-").isdigit():
        return None
    i = int(key)
    return i if -len(seq) <= i < len(seq) else None


def set_path(obj, path: str, value) -> bool:
    """把点分路径写进 obj。路径不存在、类型对不上、下标越界，一律 False，绝不抛。

    抛异常的代价是整份补丁陪葬：调用方要等整批路径走完才写文件（`apply_patch`
    的返回值也要等整批），中途一个 IndexError 就会让已经应用的那些文字编辑
    一起丢掉，而界面只看到一个 500。
    """
    keys = path.split(".")
    cur = obj
    for k in keys[:-1]:
        if isinstance(cur, list):
            i = _list_index(cur, k)
            if i is None:
                return False
            cur = cur[i]
        elif isinstance(cur, dict):
            if k not in cur or cur[k] is None:
                return False
            cur = cur[k]
        else:
            return False

    last = keys[-1]
    if isinstance(cur, list):
        i = _list_index(cur, last)
        if i is None:
            return False
        cur[i] = value
    elif isinstance(cur, dict):
        cur[last] = value
    else:
        return False
    return True


def rel_for_web(run_dir: Path, local: str | None) -> str | None:
    """本地图片路径 → 浏览器能取的 `/runs/...` URL。

    plan 里的 `local` 有**两种历史写法**，都要认：
        绝对：`C:\\...\\runs\\<id>\\images\\pool\\x.png`
        相对：`runs\\<id>\\images\\pool\\x.png`    （从项目根算）
    只认绝对路径的话，相对的那种会静默变成"没有预览"——工作台里整片槽位格子全是空的，
    看起来像一张图都没抓到，而且不报任何错。两种写法盘上都有。
    """
    if not local:
        return None
    p = Path(local)
    try:
        rel = p.relative_to(run_dir)
    except ValueError:
        parts = p.parts
        if not p.is_absolute() and parts[:2] == ("runs", run_dir.name):
            rel = Path(*parts[2:])
        else:
            return None
    url = "/runs/" + run_dir.name + "/" + rel.as_posix()
    # 换图后工作台的缩略图也要刷新：同一路径的浏览器缓存会继续显示旧图
    try:
        return f"{url}?v={int(p.stat().st_mtime)}"
    except OSError:
        return url


def apply_patch(content: dict, texts: dict | None = None, images: dict | None = None) -> dict:
    """把工作台收来的改动写进 content，返回 {applied, skipped}。

    images（槽位 → 地址）不走 set_path：它是平铺的，直接并进 content["images"]，
    渲染时 `render/template.py` 把它当"plan 没填上的槽位"的兜底读。
    """
    applied, skipped = 0, []
    for path, value in (texts or {}).items():
        if set_path(content, path, value):
            applied += 1
        else:
            skipped.append(path)

    if images:
        content.setdefault("images", {}).update(images)
        applied += len(images)

    return {"applied": applied, "skipped": skipped}


def _rel(target_dir: Path, dest: Path) -> str:
    import os

    return os.path.relpath(dest, target_dir).replace("\\", "/")


def _crop_loss(src: Path, ratio: float) -> float:
    """按槽位比例居中裁切会丢掉多少（0..1），给报告里的截断提醒用。"""
    try:
        with Image.open(src) as im:
            w, h = im.size
    except Exception:  # noqa: BLE001 - 读不出尺寸就不提醒，不阻塞渲染
        return 0.0
    current = w / h
    if current > ratio:
        return max(0.0, 1 - ratio / current)
    return max(0.0, 1 - current / ratio)


def stage_images(
    cfg: Config,
    run_dir: Path,
    slot_sources: dict[str, str | Path],
    slots: list[Slot],
    *,
    contain_slots: set[str] | None = None,
    matte: str = "#FFFFFF",
) -> tuple[dict[str, str], list[dict]]:
    """把每个槽的原图落盘 + 按槽位比例预裁。

    contain_slots 里的槽不裁内容，改用完整图 + matte 底色留白（品牌素材人像）。
    返回 (图片 href 映射, 逐槽处理日志)。原图保留在 images/，裁剪产物在 images/cropped/。
    """
    by_id = {s.id: s for s in slots}
    contain_slots = set(contain_slots or set())
    hrefs: dict[str, str] = {}
    log: list[dict] = []

    # 自己建目录。不要假定调用方已经通过 new_run_dir 建好了 images/——
    # 自检和测试直接用临时路径调 run_card，缺这一行就会在拷贝原图时崩。
    (run_dir / "images").mkdir(parents=True, exist_ok=True)

    for slot_id, source in slot_sources.items():
        slot = by_id.get(slot_id)
        if slot is None:
            log.append({"slot": slot_id, "ok": False, "reason": "未知槽位"})
            continue
        src = Path(source)
        if not src.exists():
            log.append({"slot": slot_id, "ok": False, "reason": f"原图不存在: {src}"})
            continue

        # 原图入库（保留，便于回溯和换裁切策略）
        original = run_dir / "images" / f"orig_{slot_id}{src.suffix.lower()}"
        if src.resolve() != original.resolve():
            shutil.copy2(src, original)

        framing = "contain" if slot_id in contain_slots else "cover"
        crop_loss = 0.0 if (framing == "contain" or not slot.crop) else _crop_loss(src, slot.ratio)
        try:
            out = prepare_slot_image(
                original, run_dir / "images" / "cropped", slot,
                scale=int(cfg.output.scale), framing=framing, matte=matte,
            )
        except Exception as exc:
            log.append({"slot": slot_id, "ok": False, "reason": f"预处理失败: {exc}"})
            continue

        hrefs[slot_id] = _rel(run_dir, out)
        log.append(
            {
                "slot": slot_id,
                "ok": True,
                "source": str(src),
                "original": original.name,
                "staged": out.name,
                "cropped": slot.crop,
                "framing": framing,
                "crop_loss": round(crop_loss, 4),
            }
        )
    return hrefs, log


def run_card(
    cfg: Config,
    run_dir: str | Path,
    content: dict,
    *,
    slot_sources: dict[str, str | Path] | None = None,
    export_jpeg: bool | None = None,
    contain_slots: set[str] | None = None,
    portrait_slots: set[str] | None = None,
    matte: str | None = None,
) -> dict:
    """完整跑一遍：预裁 → 渲染 → 截图 → 报告。

    contain_slots 里的槽用完整图 + matte 底色留白，不按槽位比例裁内容。
    portrait_slots 里的人像槽如果没设 contain、预裁损失又大，会在报告里提醒。
    matte 默认取 content.meta.colors.bg，与页面底色一致。
    """
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    contain_slots = set(contain_slots or set())
    portrait_slots = set(portrait_slots or set())

    # 成品口径：卡片上不出现角括号「」（见 brandkit/text.py）。生成阶段已经清过一次，
    # 这里再清是为了兜住手写的 content.json——渲染是最后一道，预览和导出必须一致。
    content = sanitize(content)

    # 品牌配色：content.meta.colors 空着就从封面 logo 取主色（人工/模型给过的配色不覆盖）。
    # 必须排在 matte 之前——品牌素材图留白用的就是页面底色；也要排在写 content.json 之前，
    # 色板随文件落盘，重跑渲染时结果一致。
    palette_info = apply_palette(content, slot_sources or {})

    if matte is None:
        matte = (((content.get("meta") or {}).get("colors") or {}).get("bg")
                 or cfg.theme.fallback_bg)

    pages = ((content.get("products") or {}).get("pages")) or []
    product_pages = len(pages) or int(cfg.template.product_pages)
    # 槽位从实际内容反推：某页只有 2 个产品时，不该存在第 3、4 个槽
    slots = slots_for_content(content) if pages else build_slots(product_pages)

    image_log: list[dict] = []
    if slot_sources:
        hrefs, image_log = stage_images(
            cfg, run_dir, slot_sources, slots,
            contain_slots=contain_slots, matte=matte,
        )
    else:
        hrefs = {}

    (run_dir / "content.json").write_text(
        json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    card = render_card(cfg, content, out_path=run_dir / "card.html", images=hrefs)

    report = capture(
        cfg, card, run_dir / "output", slots, export_jpeg=export_jpeg
    )
    # 预裁掉超过 5% 的一条边时提醒：产品图里的人像很可能被截断。
    # 只提醒产品槽——封面/故事位的大幅人像是刻意裁的，提示会变噪音。
    crop_warnings = [
        {
            "slot": e["slot"],
            "crop_loss_pct": round((e.get("crop_loss") or 0) * 100, 1),
            "message": (
                f"{e['slot']} 按槽位比例预裁会裁掉原图约 "
                f"{(e.get('crop_loss') or 0) * 100:.0f}% 的尺寸"
                f"（居中裁切，每边约 {(e.get('crop_loss') or 0) * 50:.0f}%）；"
                "如果是人物/主体，加入 image_framing.contain 改用完整图 + 底色留白"
            ),
        }
        for e in image_log
        if e.get("ok")
        and e.get("framing") == "cover"
        and e.get("slot") in portrait_slots
        and (e.get("crop_loss") or 0) >= 0.05
    ]
    # 封面代言人：分辨率太低时给提示。文字/logo 的判断在 prepare 阶段做
    # （top_edge + 来源标题 + 人名查询），这里不再用边缘密度二次判定——
    # 树枝、纱幔这类复杂背景会把干净人像误报成"压字"。
    cover_warnings: list[dict] = []
    for slot_id in ("cover_hero_1", "cover_hero_2"):
        source = (slot_sources or {}).get(slot_id)
        if not source:
            continue
        p = Path(source)
        if not p.exists():
            continue
        try:
            with Image.open(p) as im:
                w, h = im.size
        except Exception:  # noqa: BLE001
            continue
        if min(w, h) < 900 or max(w, h) < 1400:
            cover_warnings.append({
                "slot": slot_id, "kind": "分辨率",
                "message": f"{slot_id} 源图 {w}x{h} 偏小；封面人像建议短边≥900、长边≥1400",
            })
    report.update(
        {
            "brand": (content.get("brand") or {}).get("name"),
            "product_pages": product_pages,
            "total_pages": total_pages(product_pages),
            "card_html": str(card),
            "images": hrefs,
            "image_log": image_log,
            "image_framing": {
                "contain": sorted(contain_slots),
                "people": sorted(portrait_slots),
                "matte": matte,
            },
            "crop_warnings": crop_warnings,
            "cover_warnings": cover_warnings,
            "palette": palette_info,
            "slot_roles": {
                s.id: {"label": s.label, "role": s.role, "required": s.required}
                for s in slots
            },
        }
    )
    (run_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def load_content(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="渲染一张品牌卡片")
    ap.add_argument("content", help="content.json 路径")
    ap.add_argument("--images", help="images.json：{槽位id: 图片路径}")
    ap.add_argument("--brand", help="品牌名（默认取 content.brand.name）")
    ap.add_argument("--run-dir", help="指定输出目录，默认 runs/<品牌>_<时间戳>")
    ap.add_argument("--jpeg", action="store_true", help="额外导出 JPEG")
    ap.add_argument(
        "--contain-slots",
        help="逗号分隔的槽位：完整图 + 底色留白，不按槽位比例裁内容（品牌素材人像用）",
    )
    ap.add_argument(
        "--portrait-slots",
        help="逗号分隔的人像槽位；没设 contain 且预裁损失大时报告会提醒",
    )
    ap.add_argument("--matte", help="contain 留白的底色，默认取 content.meta.colors.bg")
    args = ap.parse_args(argv)

    cfg = load_config()
    content = load_content(args.content)
    brand = args.brand or (content.get("brand") or {}).get("name") or "brand"
    run_dir = Path(args.run_dir) if args.run_dir else new_run_dir(cfg, brand)

    slot_sources = load_content(args.images) if args.images else None
    contain_slots = {s.strip() for s in (args.contain_slots or "").split(",") if s.strip()}
    portrait_slots = {s.strip() for s in (args.portrait_slots or "").split(",") if s.strip()}
    report = run_card(
        cfg, run_dir, content, slot_sources=slot_sources, export_jpeg=args.jpeg,
        contain_slots=contain_slots, portrait_slots=portrait_slots, matte=args.matte,
    )

    print(f"卡片:  {report['card_html']}")
    print(f"页数:  {report['slides']} 页 -> {run_dir / 'output'}")
    print(f"槽位:  命中 {len(report['slots']) - len(report['missing'])}/{len(report['slots'])}")
    if report["missing"]:
        print(f"缺槽:  {', '.join(report['missing'])}")
    if report["overflow"]:
        print(f"溢出:  {len(report['overflow'])} 处")
        for o in report["overflow"][:8]:
            print(f"   - 第{o['slide']}页 {o['where']} 超出 {o['over']}px ({o['axis']})")
    if report["ratio_drift"]:
        print(f"比例偏移: {report['ratio_drift']}")
    if report.get("crop_warnings"):
        print("裁切提醒:")
        for w in report["crop_warnings"]:
            print(f"   - {w['message']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
