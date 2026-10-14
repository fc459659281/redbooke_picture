"""用真实浏览器验证工作台的任务恢复与自动暂存。

存在的理由：这些行为用单元测试测不出来——测的是"界面怎么理解后端的状态机"。
踩过的两次：

  * 写文案写死了 `setTimeout(loadContent, 3000)`，而一次写文案实测要 40~65 秒，
    于是界面永远停在"生成中…"，其实 content.json 早就落盘了。
  * 关掉/刷新页面就回不到没做完的任务：RUN_ID 只活在内存里，没有回去的路。

用法：先 `python app.py`，然后
    python tools/ui_probe.py                 # 离线那几段，不花钱
    python tools/ui_probe.py <run_id>        # 指定 run
    python tools/ui_probe.py --compose       # 额外真点一次"生成文案"（产生一次模型调用）

注意只用 localhost：这台机器的系统代理绕过名单里只有 localhost，127.0.0.1 会 502。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent.parent
URL = "http://localhost:8600/"
# 这台机器配了系统代理，绕过名单里只有 localhost
os.environ.setdefault("NO_PROXY", "localhost,127.0.0.1")


def _api(path: str, payload: dict | None = None) -> dict:
    req = Request(URL.rstrip("/") + path, method="POST" if payload is not None else "GET")
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        req.add_header("Content-Type", "application/json")
    with urlopen(req, body, timeout=20) as r:
        return json.load(r)


def get_content(run_id: str) -> dict:
    return _api(f"/api/runs/{quote(run_id)}/files")["content"] or {}


def post_content(run_id: str, payload: dict) -> dict:
    return _api(f"/api/runs/{quote(run_id)}/content", payload)


def newest_run(*, need_card: bool = False, need_content: bool = True) -> str:
    """按修改时间挑一个最新的、够用的 run。"""
    marker = "card.html" if need_card else ("content.json" if need_content else "plan.json")
    hits = sorted((HERE / "runs").glob("*/" + marker), key=lambda p: p.stat().st_mtime, reverse=True)
    if not hits:
        raise SystemExit(f"runs/ 下没有带 {marker} 的 run，先在工作台里跑一次")
    return hits[0].parent.name


def text(page, sel: str) -> str:
    return page.eval_on_selector(sel, "el => el.textContent.trim()")


DONE = "() => document.getElementById('st3').textContent.trim() === '已完成'"


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    do_compose = "--compose" in argv
    run = args[0] if args else newest_run(need_card=True)
    print(f"run: {run}")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        js_errors: list[str] = []
        http_404: list[str] = []

        def watch(page):
            page.on("pageerror", lambda e: js_errors.append(str(e)))
            page.on("response", lambda r: http_404.append(r.url) if r.status == 404 else None)
            return page

        # --- A：页面内注入 RUN_ID，poll() 必须自己把文案拉回来 ---
        # 单独一个 context：下面那些测"恢复"的用例，起点必须是干净的 localStorage
        ctx_a = browser.new_context()
        page = watch(ctx_a.new_page())
        page.goto(URL, wait_until="networkidle")
        page.evaluate("() => { localStorage.clear(); }")
        page.evaluate("""(run) => {
            RUN_ID = run;
            document.getElementById('metaRun').textContent = run;
            poll();
        }""", run)
        page.wait_for_function(DONE, timeout=15000)
        print("A  注入路径 st3 =", text(page, "#st3"))
        assert "品牌大事件" in page.eval_on_selector("#content", "el => el.innerHTML"), "文案表格没渲染"
        print("A  #content 已渲染文案表格")
        ctx_a.close()

        # --- R：刷新/关掉页面重开，必须回到同一个任务（用户报的那件事）---
        # 三个场景都按用户真实会做的动作走。刻意不用 goto 去"去掉 hash"——
        # 那是同文档改 fragment，不是用户会做的事，而且它和随后的 reload
        # 叠在一起时序不稳定（会偶发地既没 hash 也没 localStorage 可读）。
        ctx = browser.new_context()
        page = watch(ctx.new_page())

        # ① 打开一个带 hash 的地址（= 收藏/分享链接）
        page.goto(URL + "#run=" + run, wait_until="networkidle")
        page.wait_for_function(DONE, timeout=15000)
        assert "#run=" in page.url, f"openRun 没把任务写进 URL：{page.url}"
        has_card = page.evaluate("() => document.getElementById('preview').src.includes('card.html')")
        print(f"R  ① hash 链接恢复 st3 = {text(page,'#st3')}  预览已挂 = {has_card}")
        assert "品牌大事件" in page.eval_on_selector("#content", "el => el.innerHTML"), "恢复后没有文案"
        assert page.eval_on_selector("#btnRender", "el => el.disabled") is False, "有文案时渲染按钮该可用"
        assert has_card, "这个 run 有 card.html，预览却没挂上"

        # 槽位缩略图不能有加载失败的。这条曾经漏过：图路径给的是 images/cropped/，
        # 而那批文件要到出图阶段才生成，于是刚抓完站整片格子全空，
        # 看起来像"一张图都没抓到"——而所有断言和单元测试都还是绿的。
        # 真正管用的那条在下面的 V。
        page.wait_for_timeout(2500)
        thumbs = page.evaluate("""() => {
            const imgs = [...document.querySelectorAll('#slots img')];
            return {total: imgs.length, painted: imgs.filter(i => i.naturalWidth > 0).length};
        }""")
        print(f"R  槽位缩略图：{thumbs['painted']}/{thumbs['total']} 画出来了")
        assert thumbs["painted"] == thumbs["total"], \
            f"有 {thumbs['total'] - thumbs['painted']} 张缩略图没加载出来：{thumbs}"

        # ② 关掉标签页，从新标签页打开首页（只剩 localStorage 可依）
        page.close()
        page = watch(ctx.new_page())
        page.goto(URL, wait_until="networkidle")
        page.wait_for_function(DONE, timeout=15000)
        assert "品牌大事件" in page.eval_on_selector("#content", "el => el.innerHTML"), \
            "localStorage 那条路没把界面恢复回来"
        print("R  ② 新标签页恢复 st3 =", text(page, "#st3"))

        # ③ 同一个页面上按 F5
        page.reload(wait_until="networkidle")
        page.wait_for_function(DONE, timeout=15000)
        print("R  ③ F5 之后 st3 =", text(page, "#st3"))

        # ④ 记住的任务没了：必须干净收场，不留死路、不报 JS 错
        page.evaluate("() => localStorage.setItem('xhs_workbench.last_run', '不存在_20200101_000000')")
        page.close()
        page = watch(ctx.new_page())
        page.goto(URL, wait_until="networkidle")
        page.wait_for_timeout(1500)
        assert page.evaluate("() => RUN_ID") is None, "不存在的任务不该被挂上"
        assert page.eval_on_selector_all("#taskList option", "els => els.length") >= 1, "任务列表不该空"
        print("R  ④ 不存在的任务：已干净回退，列表仍有",
              page.eval_on_selector_all("#taskList option", "els => els.length"), "项")

        # --- B（可选，花钱）：真点一次"生成文案" ---
        if do_compose:
            page.goto(URL + "#run=" + run, wait_until="networkidle")
            page.wait_for_function("() => !!RUN_ID", timeout=15000)
            print("B  点击 生成文案 …")
            t0 = time.time()
            page.click("#btnCompose")
            page.wait_for_function(DONE, timeout=300000)
            print(f"B  st3 = {text(page,'#st3')}  耗时 {time.time()-t0:.0f}s")
            prog = page.eval_on_selector("#prog", "el => el.textContent")
            assert "开始写文案" in prog and "content.json 已写出" in prog, "进度心跳没出现"
            print("B  进度心跳:", [l.strip() for l in prog.splitlines() if "文案" in l])

        # --- S：在 iframe 里改字，必须自动落盘（并且能原样复原）---
        # 挑一个真有 card.html 的 run——只有渲染过的任务才有 iframe 可编辑面
        s_run = run
        page.goto(URL + "#run=" + s_run, wait_until="networkidle")
        page.wait_for_function("() => RUNNING === false && BASE !== null", timeout=20000)
        before = get_content(s_run)
        original = ((before.get("story") or {}).get("text")) or ""
        sentinel = "自动暂存验证" + time.strftime("%H%M%S")

        frame = page.frame_locator("#preview")
        el = frame.locator('[data-emit="story.text"]')
        el.click()
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/content" in r.url, timeout=20000
        ) as ri:
            page.keyboard.press("Control+A")
            page.keyboard.type(sentinel)
        body = ri.value.json()
        print(f"S  自动暂存返回 applied={body['applied']} skipped={len(body['skipped'])}")
        assert body["applied"] >= 1, f"自动暂存没写进去：{body}"
        assert "story.text" not in body["skipped"], f"正文竟然被跳过了：{body}"
        page.wait_for_function(
            "() => document.getElementById('saveState').textContent.includes('已保存')", timeout=10000
        )
        print("S  #saveState =", text(page, "#saveState"))

        after = get_content(s_run)
        assert (((after.get("story") or {}).get("text")) or "") == sentinel, "落盘的内容和敲进去的不一致"
        print("S  落盘内容已核对")

        # 改完就刷新，字必须还在（这才是"关掉页面不丢"）
        page.reload(wait_until="networkidle")
        page.wait_for_function("() => RUNNING === false && BASE !== null", timeout=20000)
        assert (((get_content(s_run).get("story") or {}).get("text")) or "") == sentinel, "刷新后改动丢了"
        print("S  刷新后改动仍在")

        # 复原，别把用户的 run 改坏
        post_content(s_run, {"texts": {"story.text": original}})
        assert (((get_content(s_run).get("story") or {}).get("text")) or "") == original, "复原失败"
        print("S  已复原原文")

        # --- T：任务列表能列出来，也能切过去 ---
        opts = page.eval_on_selector_all("#taskList option", "els => els.map(e => e.value)")
        labels = page.eval_on_selector_all("#taskList option", "els => els.map(e => e.textContent)")
        print(f"T  列表 {len(opts)} 项，首项：{labels[0]}")
        assert len(opts) >= 1 and all(opts), "任务列表为空或有空值"
        others = [o for o in opts if o != page.evaluate("() => RUN_ID")]
        if others:
            page.select_option("#taskList", others[0])
            page.wait_for_function(f"() => RUN_ID === {others[0]!r}", timeout=15000)
            assert "#run=" in page.url, "切换任务后 URL 没跟上"
            print(f"T  已切到 {others[0]}，URL hash 已更新")
        else:
            print("T  只有一个任务，跳过切换")

        # --- V：槽位格子必须把已分配的图**画出来** ---
        # 这条是补的：曾经图路径给 images/cropped/，而那批文件要到出图阶段才生成，
        # 于是刚抓完站整片格子全空，看起来像"一张图都没抓到"，而当时所有断言都是绿的。
        plan_run = newest_run(need_content=False)
        page.goto(URL + "#run=" + plan_run, wait_until="networkidle")
        page.wait_for_function("() => RUNNING === false", timeout=20000)
        page.wait_for_timeout(4000)
        v = page.evaluate("""() => {
            const slots = [...document.querySelectorAll('#slots .slot')];
            const imgs = [...document.querySelectorAll('#slots img')];
            return {boxes: slots.length,
                    filled: slots.filter(s => !s.classList.contains('empty')).length,
                    imgs: imgs.length,
                    painted: imgs.filter(i => i.naturalWidth > 0).length};
        }""")
        print(f"V  {plan_run}\n   格子={v['boxes']} 已填={v['filled']} img={v['imgs']} 画出来={v['painted']}")
        assert v["filled"] > 0, "这个 run 的 plan 里有已分配的图，格子上却一个都没有"
        assert v["imgs"] == v["filled"], f"已填 {v['filled']} 个槽，却只放了 {v['imgs']} 个 img"
        assert v["painted"] == v["imgs"], f"有 {v['imgs'] - v['painted']} 张缩略图没画出来"

        assert not js_errors, f"页面 JS 报错: {js_errors}"
        print("\n通过：页面无 JS 报错。")
        if http_404:
            print(f"注意：{len(http_404)} 个 404（渲染前的槽位缩略图属预期）")
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
