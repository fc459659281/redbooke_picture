"""本地工作台。

    python app.py            # 然后打开 http://127.0.0.1:8600

设计要点：
  * 只绑 127.0.0.1，无登录——这是个本机工具，不该暴露到网络上
  * 预览用 iframe 直接载入生成出来的 card.html，编辑也在那张页面上做，
    导出由后端 Playwright 截**同一个文件**，所以预览和成品必然一致
  * Playwright 的同步 API 不能跑在 asyncio 事件循环里，所有阶段都丢进线程池
  * 每个阶段单独一个接口，可以只重跑需要重跑的那一步
"""

from __future__ import annotations

import json
import shutil
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from brandkit import compliance
from brandkit.ai.client import AIClient, AIError
from brandkit.ai.disambiguate import disambiguate
from brandkit.assign import image_key, rank_candidates
from brandkit.config import load_config, save_local_overrides
from brandkit.pipeline import (
    apply_patch,
    new_run_dir,
    rel_for_web,
    run_artifacts,
    split_run_name,
)
from brandkit.prepare import plan_to_content
from brandkit.render.shot import open_card, measure_text_fit
from brandkit.slots import build_slots, slots_for_content
from brandkit.run import stage_compose, stage_prepare, stage_refine, stage_render

CFG = load_config()
CFG.ensure_dirs()
HERE = Path(__file__).resolve().parent
EXECUTOR = ThreadPoolExecutor(max_workers=2)

app = FastAPI(title="小红书品牌卡片工作台")
JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()
# content.json 是"读-改-写"，而自动暂存之后它变成周期性写入：防抖触发和切后台 flush
# 可能重叠，不加锁会丢一份补丁。与 JOBS 的 _LOCK 分开，别互相等。
_WRITE_LOCK = threading.Lock()
SERVER_STARTED = time.time()


def _stale_code() -> str | None:
    """进程启动之后 .py 又被改过 → 内存里的模块已经是旧的了。

    这类"改了代码没重启"曾经让用户点「重新抓站」跑出一份用旧逻辑抓的 plan
    （代言人位上仍是一张产品图），而界面上完全看不出来。宁可挡住并说清楚，
    也不要静默用旧代码跑。

    不依赖 uvicorn 的 --reload：本机实测它只触发了第一次，之后改 .py 不再重启，
    那种"有时生效"的保护比没有更糟。
    """
    # 只看**服务真正会加载的**文件：app.py、config.yaml、brandkit/**。
    # 扫整个项目会把 tools/ 和随手放的脚本也算进去，一次误报就把阶段全挡了
    # （第一次实现就栽在这上面：自己建了个临时 .py 当验证脚本，结果把接口挡成 503）。
    watched = [HERE / "app.py", HERE / "config.yaml"]
    watched += list((HERE / "brandkit").rglob("*.py"))
    newest = 0.0
    for p in watched:
        if "__pycache__" in p.parts:
            continue
        try:
            newest = max(newest, p.stat().st_mtime)
        except OSError:
            pass
    if newest > SERVER_STARTED + 2.0:
        return datetime.fromtimestamp(newest).strftime("%m-%d %H:%M:%S")
    return None


# ---------------- 任务状态 ----------------
def _job(run_id: str) -> dict:
    with _LOCK:
        if run_id not in JOBS:
            JOBS[run_id] = {
                "run_id": run_id, "stage": "idle", "progress": [],
                "running": False, "error": None,
            }
        return JOBS[run_id]


def _log(run_id: str, msg: str) -> None:
    job = _job(run_id)
    job["progress"].append({"at": datetime.now().strftime("%H:%M:%S"), "msg": msg})
    job["progress"] = job["progress"][-200:]
    print(f"[{run_id}] {msg}")


def _run_stage(run_id: str, stage: str, fn) -> None:
    """在线程池里跑一个阶段。失败要把原始错误留在状态里，不要吞掉。"""
    stale = _stale_code()
    if stale:
        raise HTTPException(
            503,
            f"工作台跑的是旧代码：{stale} 之后改过 .py，但这个进程还加载着改之前的模块。"
            "重启一下 `python app.py` 再点——否则这一阶段会用旧逻辑跑。",
        )
    job = _job(run_id)
    if job["running"]:
        raise HTTPException(409, f"上一个阶段还在跑：{job['stage']}")
    job["running"] = True
    job["stage"] = stage
    job["error"] = None

    def worker() -> None:
        try:
            result = fn()
            job["result_" + stage] = result if isinstance(result, (dict, list)) else None
            job["stage"] = "done:" + stage
        except AIError as exc:
            job["error"] = {"kind": "ai", "message": str(exc)}
            job["stage"] = "failed:" + stage
        except Exception as exc:  # noqa: BLE001 - 要把完整栈留给用户排查
            job["error"] = {"kind": "internal", "message": str(exc),
                            "trace": traceback.format_exc()[-2000:]}
            job["stage"] = "failed:" + stage
        finally:
            job["running"] = False

    EXECUTOR.submit(worker)


def _run_dir(run_id: str) -> Path:
    """run_id → 目录。必须挡住路径穿越。

    从前 run_id 只来自服务端自己；现在它会来自 URL fragment（也就是来自一个链接），
    而 DELETE /api/runs/{id} 紧接着就是 rmtree。本机无鉴权工具也值这四行。
    """
    root = CFG.runs_dir.resolve()
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        raise HTTPException(400, f"非法的 run id：{run_id}")
    d = (root / run_id).resolve()
    if not d.is_relative_to(root) or not d.is_dir():
        raise HTTPException(404, f"没有这个 run：{run_id}")
    return d


def _read_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------- 请求模型 ----------------
class DisambiguateReq(BaseModel):
    brand: str
    category: str = ""


class StartReq(BaseModel):
    brand: str
    site_url: str = ""
    # 传 run_id 会往已有目录里重跑抓站，而 prepare 是无条件重写 plan.json 的，
    # 会抹掉手动换过的图。前端因此不再传它（重新抓站一律新建任务），这里保留
    # 作为"原地重跑"的接缝。
    run_id: str | None = None


class ContentPatch(BaseModel):
    texts: dict[str, str] = {}
    images: dict[str, str] = {}


class SlotImageReq(BaseModel):
    slot: str
    local: str | None = None
    url: str | None = None


class ModelReq(BaseModel):
    model: str
    vision_model: str | None = None
    vision_matcher: bool | None = None
    base_url: str | None = None
    token: str | None = None


class ModelProbeReq(BaseModel):
    # 只用于"按输入框里的地址和 key 试一次能不能列出模型"，不落盘
    base_url: str | None = None
    token: str | None = None


# ---------------- 基础信息 ----------------
def _token_set() -> bool:
    return bool(str(CFG.ai.token or "").strip())


@app.get("/api/config")
def api_config() -> dict:
    slots = build_slots(int(CFG.template.product_pages))
    return {
        "account_name": CFG.account_name,
        "model": CFG.ai.model,
        "vision_model": CFG.ai.vision_model,
        "vision_matcher": bool(CFG.ai.vision_matcher),
        "base_url": CFG.ai.base_url,
        # 不回传 key 本身：界面只知道"设没设"，留空即不修改
        "token_set": _token_set(),
        "budgets": CFG.as_dict().get("copy_budget"),
        "slots": [
            {"id": s.id, "page": s.page, "label": s.label, "role": s.role,
             "required": s.required, "ratio": s.ratio}
            for s in slots
        ],
        "runs": sorted([p.name for p in CFG.runs_dir.glob("*") if p.is_dir()], reverse=True)[:40],
        # 前端据此提示"服务是旧代码，重启一下"——比让人对着奇怪的结果猜要好
        "stale_code": _stale_code(),
    }


# ---------------- 模型设置 ----------------
def _clean_model_id(value: str, field: str) -> str:
    """模型名来自用户输入，会原样进请求体和 config.local.yaml。"""
    model = (value or "").strip()
    if not model:
        raise HTTPException(400, f"{field}不能为空")
    if len(model) > 200 or any(ch.isspace() or ord(ch) < 32 for ch in model):
        raise HTTPException(400, f"{field} 格式不对：不能含空白、换行或超过 200 字")
    return model


def _clean_base_url(value: str) -> str:
    url = (value or "").strip().rstrip("/")
    if not url:
        raise HTTPException(400, "网关地址不能为空")
    if len(url) > 500 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise HTTPException(400, "网关地址格式不对：不能含空白或换行")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "网关地址要以 http:// 或 https:// 开头")
    return url


def _clean_token(value: str) -> str:
    token = (value or "").strip()
    if not token:
        raise HTTPException(400, "API Key 不能为空（留空表示不修改）")
    if len(token) > 500 or any(ch.isspace() or ord(ch) < 32 for ch in token):
        raise HTTPException(400, "API Key 格式不对：不能含空白或换行")
    return token


def _any_job_running() -> str | None:
    with _LOCK:
        for run_id, job in JOBS.items():
            if job.get("running"):
                return run_id
    return None


def _probe_models(base_url: str, token: str) -> dict:
    """用给定的地址和 key 列一次模型。列不出来不算错误——界面允许手填。"""
    client = AIClient.from_config(CFG)
    client.base_url = base_url.rstrip("/")
    client.token = token
    # 列模型是交互动作，不能等满 config.ai.timeout（180 秒）；网关没起时
    # 连接会被立刻拒绝，但网关卡住时这个值决定界面要转多久。
    client.timeout = 8.0
    try:
        return {"models": client.list_models(), "error": None}
    except AIError as exc:
        return {"models": [], "error": str(exc)}
    finally:
        client.close()


@app.get("/api/models")
def api_models() -> dict:
    """当前配置下网关有哪些模型。"""
    return {
        "current": CFG.ai.model,
        "vision_model": CFG.ai.vision_model,
        "base_url": CFG.ai.base_url,
        "token_set": _token_set(),
        **_probe_models(str(CFG.ai.base_url), str(CFG.ai.token)),
    }


@app.post("/api/models")
def api_models_probe(req: ModelProbeReq) -> dict:
    """按界面里还没保存的地址 / key 试列一次模型，供"重新读取模型列表"用。"""
    base_url = _clean_base_url(req.base_url) if req.base_url is not None else str(CFG.ai.base_url)
    token = _clean_token(req.token) if req.token is not None else str(CFG.ai.token)
    return {
        "current": CFG.ai.model,
        "vision_model": CFG.ai.vision_model,
        "base_url": base_url,
        "token_set": bool(token.strip()),
        **_probe_models(base_url, token),
    }


@app.post("/api/model")
def api_set_model(req: ModelReq) -> dict:
    """切换模型/网关/Key：立刻对后续阶段生效，并存进 config.local.yaml 供重启后沿用。

    正在跑的阶段不换：一个任务里前半段和后半段用不同模型，出了怪结果
    没法归因，而且已经发出去的调用也回不来。
    """
    running = _any_job_running()
    if running:
        raise HTTPException(409, f"任务 {running} 还在跑，等它结束再换模型")
    model = _clean_model_id(req.model, "文案模型")
    patch: dict = {"ai": {"model": model}}
    if req.vision_model is not None:
        patch["ai"]["vision_model"] = _clean_model_id(req.vision_model, "视觉模型")
    if req.vision_matcher is not None:
        patch["ai"]["vision_matcher"] = bool(req.vision_matcher)
    if req.base_url is not None:
        patch["ai"]["base_url"] = _clean_base_url(req.base_url)
    if req.token is not None:
        patch["ai"]["token"] = _clean_token(req.token)
    with _WRITE_LOCK:
        save_local_overrides(CFG, patch)
        for key, value in patch["ai"].items():
            CFG.ai[key] = value
    print(f"模型配置已更新：{CFG.ai.model} @ {CFG.ai.base_url}（已写入 config.local.yaml）")
    return {"model": CFG.ai.model, "vision_model": CFG.ai.vision_model,
            "vision_matcher": bool(CFG.ai.vision_matcher),
            "base_url": CFG.ai.base_url, "token_set": _token_set()}


@app.post("/api/disambiguate")
def api_disambiguate(req: DisambiguateReq) -> dict:
    client = AIClient.from_config(CFG)
    try:
        return {"candidates": disambiguate(client, req.brand, req.category)}
    except AIError as exc:
        raise HTTPException(502, str(exc)) from exc
    finally:
        client.close()


# ---------------- 阶段 1 ----------------
@app.post("/api/runs")
def api_start(req: StartReq) -> dict:
    if not req.site_url and not req.run_id:
        raise HTTPException(400, "需要官网地址（先用 /api/disambiguate 拿到候选）")
    run_id = req.run_id or new_run_dir(CFG, req.brand).name
    run_dir = CFG.runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    _job(run_id)

    _run_stage(run_id, "prepare", lambda: stage_prepare(
        CFG, run_dir, req.site_url, req.brand,
        progress=lambda m: _log(run_id, m),
        allow_ai=True,      # 规则认不出导航栏目时叫一次模型兜底（CLI 的 --skip-ai 传 False）
    ))
    return {"run_id": run_id}


def _plan_slots(plan: dict | None) -> list[dict] | None:
    """这个 run 实际有哪些槽位。

    不能用 /api/config 那份 build_slots(template.product_pages)——那是"满配 3 页共 17 槽"
    的规范表。某个品牌只认到 1 页产品、甚至一页都没认到时，界面还摆 17 个格子，
    点进去必然 404，而且"已填 5/17"看起来像差得很多，其实一个都没少。
    """
    if not plan:
        return None
    return [
        {"id": s.id, "label": s.label, "role": s.role, "required": s.required}
        for s in slots_for_content(plan_to_content(plan))
    ]


def _product_slots(doc: dict | None) -> set[str]:
    """一个 plan / content 里出现的产品槽 id 集合。"""
    return {it.get("slot") for p in ((doc or {}).get("products") or {}).get("pages") or []
            for it in (p.get("items") or []) if it.get("slot")}


@app.get("/api/runs/{run_id}")
def api_status(run_id: str) -> dict:
    run_dir = _run_dir(run_id)
    job = _job(run_id)
    plan = _read_json(run_dir / "plan.json")
    report = _read_json(run_dir / "report.json")
    content = _read_json(run_dir / "content.json")
    art = run_artifacts(run_dir)
    return {
        "run_id": run_id,
        "stage": job["stage"],
        "running": job["running"],
        "progress": job["progress"][-40:],
        "error": job["error"],
        "has": art["has"],
        "updated_at": art["updated_at"],
        "slots": _plan_slots(plan),
        # 文案是不是这一次抓站之前写的。重抓站只重写 plan.json，**不碰 content.json**，
        # 于是产品页还是旧的（常常一页都没有）——出图出来就是缺产品页的三页，
        # 而界面上"文案已完成"看着一切正常。比 mtime 可靠：渲染也会回写 content.json。
        "content_stale": bool(plan and content and _product_slots(content) != _product_slots(plan)),
        # card.html 的 mtime：前端据此决定要不要重载 iframe。今天是无条件用
        # ?t=Date.now() 重载，每次重载都会静默丢掉 iframe 里还没存的输入。
        "card_at": art["at"].get("card"),
        "plan_summary": None if not plan else {
            "brand": plan.get("brand"),
            "semantic_pages": plan.get("semantic_pages"),
            "product_pages": [p["heading"] for p in plan["products"]["pages"]],
            "unfilled_slots": plan.get("unfilled_slots"),
            "image_review": plan.get("image_review"),
            "dropped_products": len(plan.get("dropped_products") or []),
            "images": {k: {"alt": v.get("alt"), "score": v.get("score"),
                           # 缩略图给的是 plan 里那张**原图**（images/pool/ 下的），
                           # 不是 images/cropped/slot_*.jpg——预裁产物要到出图阶段才有，
                           # 刚抓完站时那批文件根本不存在，界面于是整片格子全空，
                           # 看起来像"什么都没抓到"。
                           "preview": rel_for_web(run_dir, v.get("local"))}
                       for k, v in (plan.get("images") or {}).items()},
        },
        "compliance": _read_json(run_dir / "compliance.json"),
        "copy_compliance": (_read_json(run_dir / "copy_pack.json") or {}).get("compliance"),
        "report": None if not report else {
            "pages": report.get("pages"), "slides": report.get("slides"),
            "overflow": report.get("overflow"), "missing": report.get("missing"),
            "text_fit": report.get("text_fit"),
            # 产品图按槽位比例预裁可能切掉人物；封面代言人可能低清/带字
            "crop_warnings": report.get("crop_warnings"),
            "cover_warnings": report.get("cover_warnings"),
        },
    }


# ---------------- 任务列表 ----------------
@app.get("/api/tasks")
def api_tasks(limit: int = 40) -> dict:
    """列出所有任务（=run 目录），供界面挂回去。

    刻意只 stat、不解析 JSON：品牌就在目录名里，进度就是产物在不在，
    时间就是产物的 mtime 最大值。真正要读内容的只有挂上某个任务那一次。
    """
    tasks = []
    for p in CFG.runs_dir.iterdir() if CFG.runs_dir.exists() else []:
        # runs/_selftest 之类的一次性目录不是任务
        if not p.is_dir() or p.name.startswith(("_", ".")):
            continue
        art = run_artifacts(p)
        # 只建了目录、什么都没跑成的空壳不算任务（new_run_dir 会留下 images/ + output/）。
        # 注意判据是"一个产物都没有"，不是"没有 plan/crawl"——早期手工跑出来的 run
        # 只有 content/card/output，那也是要能打开的任务。
        if not any(art["has"].values()):
            continue
        brand, stamp = split_run_name(p.name)
        job = JOBS.get(p.name) or {}
        tasks.append({
            "run_id": p.name,
            "brand": brand,
            "stamp": stamp,
            "updated_at": art["updated_at"],
            "has": art["has"],
            "running": bool(job.get("running")),
            "stage": job.get("stage"),
        })
    # 按"最后动过"排：自动暂存会刷新 content.json 的 mtime，刚编辑的任务浮到最上面，
    # 这才是这个列表要回答的问题（"我上次弄的是哪个"）。按名字排只是碰巧能用。
    tasks.sort(key=lambda t: t["updated_at"] or 0, reverse=True)
    return {"tasks": tasks[: max(1, min(limit, 200))]}


# ---------------- 阶段 2 / 3 / 4 ----------------
@app.post("/api/runs/{run_id}/compose")
def api_compose(run_id: str) -> dict:
    run_dir = _run_dir(run_id)
    plan = _read_json(run_dir / "plan.json")
    if not plan:
        raise HTTPException(400, "先跑阶段 1（抓站）")
    brand = (plan.get("brand") or {}).get("name") or ""
    _run_stage(run_id, "compose", lambda: {
        "content": stage_compose(CFG, run_dir, plan, brand_hint=brand,
                                 progress=lambda m: _log(run_id, m))
    })
    return {"run_id": run_id}


@app.post("/api/runs/{run_id}/refine")
def api_refine(run_id: str) -> dict:
    run_dir = _run_dir(run_id)
    content = _read_json(run_dir / "content.json")
    if not content:
        raise HTTPException(400, "先跑阶段 2（写文案）")
    _run_stage(run_id, "refine", lambda: stage_refine(CFG, run_dir, content))
    return {"run_id": run_id}


@app.post("/api/runs/{run_id}/render")
def api_render(run_id: str, jpeg: bool = False) -> dict:
    run_dir = _run_dir(run_id)
    content = _read_json(run_dir / "content.json")
    if not content:
        raise HTTPException(400, "先跑阶段 2（写文案）")

    def job_fn() -> dict:
        # 渲染前把 iframe 里改过的东西落盘，避免"改了但没导出"
        report = stage_render(CFG, run_dir, content, export_jpeg=jpeg)
        return {"report": report}

    _run_stage(run_id, "render", job_fn)
    return {"run_id": run_id}


# ---------------- 选图 ----------------
def _series_srcs_for_slot(plan: dict, crawl_js: dict, slot: str) -> set[str]:
    """这个产品槽属于哪个系列页，把那页卡片的 src 收出来。

    产品槽的候选必须来自它**自己那一页系列**。整池子里挑等于没挑：
    产品槽在 `assign.PRODUCT_HINTS` 里没有任何文字线索，打分对每个产品槽都一样，
    于是"点哪个产品槽看到的候选列表都完全相同"——挑来挑去就挑出重复的图。
    """
    heading = next(
        (p.get("heading") for p in (plan.get("products") or {}).get("pages") or []
         if any(it.get("slot") == slot for it in (p.get("items") or []))),
        None,
    )
    if not heading:
        return set()
    for s in crawl_js.get("series") or []:
        if (s.get("name") or "").strip() == heading.strip():
            return {(c.get("src") or "").split("?")[0]
                    for c in (s.get("cards") or []) if c.get("src")}
    return set()


@app.get("/api/runs/{run_id}/candidates/{slot}")
def api_candidates(run_id: str, slot: str, limit: int = 12) -> dict:
    """某个槽位的候选图。供界面拖拽/点选换图。"""
    run_dir = _run_dir(run_id)
    plan = _read_json(run_dir / "plan.json")
    pool = _read_json(run_dir / "images" / "pool.json") or []
    if not plan:
        raise HTTPException(400, "先跑阶段 1")
    # 与界面上的网格同源，否则格子点得动、接口却不认这个槽位
    slots = {s.id: s for s in slots_for_content(plan_to_content(plan))}
    target = slots.get(slot)
    if target is None:
        raise HTTPException(404, f"没有这个槽位：{slot}")

    crawl_js = _read_json(run_dir / "crawl.json") or {}
    # rank_candidates 需要 crawl 里的 pages/series 带 url 字段，slim 版本正好有
    crawl_like = {
        "pages": {r: type("P", (), {"url": v.get("url")})() for r, v in (crawl_js.get("pages") or {}).items()},
        "series": [{"url": s.get("url")} for s in (crawl_js.get("series") or [])],
        "home": type("P", (), {"url": (crawl_js.get("home") or {}).get("url")})(),
    }
    # 别的槽已经用掉的图不能再进候选——同一张图占两个槽就是"产品图重复"。
    # 从前没传 exclude，于是产品槽的候选里永远躺着已经选过的那几张。
    used: set[str] = set()
    for sid, v in (plan.get("images") or {}).items():
        if sid != slot:
            used |= image_key(v)

    scoped = pool
    if slot.startswith("product_"):
        want = _series_srcs_for_slot(plan, crawl_js, slot)
        if want:
            scoped = [e for e in pool if (e.get("src") or "").split("?")[0] in want] or pool

    ranked = rank_candidates(target, scoped, crawl_like, limit=limit, exclude=used)
    current = (plan.get("images") or {}).get(slot) or {}

    # 官网图片池的候选
    candidates = [
        {"local": c.get("local"), "src": c.get("src"), "alt": c.get("alt"),
         "score": c.get("score"), "reasons": c.get("reasons"),
         "dims": f"{c.get('w')}x{c.get('h')}" if c.get("w") else "",
         "origin": "官网", "preview": rel_for_web(run_dir, c.get("local"))}
        for c in ranked
    ]
    # 搜索来的候选也要能选。只有官网素材的槽位（代言人那两张）就靠这批。
    for c in ((plan.get("search_candidates") or {}).get(slot, {}) or {}).get("candidates", []):
        candidates.append({
            "local": c.get("local"), "src": c.get("src"), "alt": c.get("alt"),
            "score": c.get("score"), "reasons": c.get("reasons"),
            "dims": c.get("dims"), "engine": c.get("engine"),
            "from_site": c.get("from_site"),
            "origin": "搜索", "preview": rel_for_web(run_dir, c.get("local")),
        })
    # 混在一起后必须按分排序，否则最好的（常常是搜索来的）会排在官网候选后面，
    # 界面上第一眼看不出哪个好
    candidates.sort(key=lambda x: -(x.get("score") or 0))

    return {
        "slot": slot,
        "role": target.role,
        "ratio": target.ratio,
        "current": {"local": current.get("local"), "alt": current.get("alt")},
        "candidates": candidates,
        "pool_size": len(pool),
        "search_note": ((plan.get("search_candidates") or {}).get(slot, {}) or {}).get("note"),
    }


@app.post("/api/runs/{run_id}/slot")
def api_set_slot(run_id: str, req: SlotImageReq) -> dict:
    """给某个槽位换图。支持选候选池里的图（local），或直接给一个 URL。"""
    run_dir = _run_dir(run_id)
    plan = _read_json(run_dir / "plan.json")
    if not plan:
        raise HTTPException(400, "先跑阶段 1")
    images = plan.setdefault("images", {})

    if req.local:
        images[req.slot] = {
            "local": req.local, "src": None, "alt": "(手动选择)",
            "score": None, "reasons": ["手动指定"],
        }
    elif req.url:
        # 远程链接先记下来，渲染阶段会下载到本地再预裁
        images[req.slot] = {
            "local": None, "src": req.url, "alt": "(手动指定链接)",
            "score": None, "reasons": ["手动指定"], "remote": True,
        }
    else:
        images.pop(req.slot, None)

    (run_dir / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "unfilled": [s for s in plan.get("unfilled_slots") or [] if s != req.slot]}


# ---------------- 编辑落盘 ----------------
@app.post("/api/runs/{run_id}/content")
def api_patch_content(run_id: str, patch: ContentPatch) -> dict:
    """接收 iframe 里改过的文字与图片地址。

    路径是 iframe 通过 data-emit 收集来的点分路径，直接写回 content.json。
    图片那部分只改 content.images（槽位 -> 地址），不碰 plan 的本地文件映射。

    这个接口现在被自动暂存周期性地打，所以：读-改-写整段加锁；路径写不进去
    （越界下标、content 里没这个键）一律记 skipped 而不是抛——抛出去就是 500，
    而调用方要等整批走完才写文件，一个坏路径会让整份补丁陪葬。
    """
    run_dir = _run_dir(run_id)
    with _WRITE_LOCK:
        content = _read_json(run_dir / "content.json")
        if not content:
            raise HTTPException(400, "还没有 content.json")
        result = apply_patch(content, patch.texts, patch.images)
        (run_dir / "content.json").write_text(
            json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return result


@app.post("/api/runs/{run_id}/check")
def api_check(run_id: str) -> dict:
    """随时重跑合规检查（纯规则，不花模型）。"""
    run_dir = _run_dir(run_id)
    content = _read_json(run_dir / "content.json")
    if not content:
        raise HTTPException(400, "还没有 content.json")
    hits = compliance.check(content, list((CFG.compliance or {}).get("banned_words") or []))
    return compliance.summarize(hits)


@app.get("/api/runs/{run_id}/textfit")
def api_textfit(run_id: str) -> dict:
    """实时量当前 card.html 的文字余量。改完文案点一下就知道会不会被裁。"""
    run_dir = _run_dir(run_id)
    card = run_dir / "card.html"
    if not card.exists():
        raise HTTPException(400, "还没有 card.html，先渲染一次")
    with open_card(card, CFG) as page:
        return {"text_fit": measure_text_fit(page)}


@app.get("/api/runs/{run_id}/files")
def api_files(run_id: str) -> dict:
    run_dir = _run_dir(run_id)
    return {
        "run_id": run_id,
        "plan": _read_json(run_dir / "plan.json"),
        "content": _read_json(run_dir / "content.json"),
        "facts": _read_json(run_dir / "facts.json"),
        "compliance": _read_json(run_dir / "compliance.json"),
        "report": _read_json(run_dir / "report.json"),
        "copy": (run_dir / "copy.md").read_text(encoding="utf-8")
        if (run_dir / "copy.md").exists() else None,
    }


@app.delete("/api/runs/{run_id}")
def api_delete(run_id: str) -> dict:
    run_dir = _run_dir(run_id)
    shutil.rmtree(run_dir)
    with _LOCK:
        JOBS.pop(run_id, None)
    return {"deleted": run_id}


# ---------------- 静态 ----------------
# card.html 里的字体用相对路径指向 assets/fonts/fonts.css，所以 assets 也要挂出来，
# 否则在浏览器里预览时字体会静默退化成系统黑体（而这正是本地化字体要避免的事）。
app.mount("/assets", StaticFiles(directory=str(CFG.assets_dir)), name="assets")
app.mount("/runs", StaticFiles(directory=str(CFG.runs_dir)), name="runs")
app.mount("/", StaticFiles(directory=str(HERE / "web"), html=True), name="web")


if __name__ == "__main__":
    import uvicorn

    print(f"工作台: http://localhost:8600   模型: {CFG.ai.model}")
    uvicorn.run(app, host="127.0.0.1", port=8600, log_level="info")
