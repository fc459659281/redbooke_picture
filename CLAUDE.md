# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

小红书图文 — a generator that turns **a brand name into a finished 6-page Xiaohongshu card deck** plus the post copy. It scrapes the brand's official site, assigns images to 17 fixed slots, writes the copy with an LLM against those sources, renders a Jinja2 template, and screenshots each page with Playwright at 1200×1600.

**Read `docs/设计决策.md` before changing behaviour** — it is the frozen contract, and its section 7 records design calls that were *wrong* at planning time and got corrected during implementation (copy budgets, the overflow criterion, the cover name line, image scoring weights). Re-deriving those from scratch wastes real money, because two of them cost LLM calls to discover.

`docs/实现计划.md` has the build order, the module map, and a table of pitfalls already hit.

## Architecture

```
app.py                  local workbench (FastAPI + single-page HTML). Run: python app.py
web/index.html          the workbench UI
brandkit/
  config.py             loads config.yaml; all tunables live there, not in code
  slots.py              THE 17 IMAGE SLOTS — measured geometry, ratios, semantic roles.
                        Single source of truth for rendering, pre-cropping and regression.
  layout.py             product pagination rules (why 5 products → [3,2] not [4,1])
  colors.py             theme colours + derived literals (hover, alpha, tint) from the brand colour
  assign.py             scores images against slots; product name↔image pairing
  prepare.py            non-AI stage: crawl → download → pair → assign → plan.json
  run.py                staged pipeline: prepare → compose → refine → render
  pipeline.py           run_card(): content + images → card.html → PNGs → report
  compliance.py         advertising-law / efficacy word check (rule-based, no model)
  regression.py         compares output against the 谷雨 baseline
  fonts.py              localises Google Fonts (silent fallback to system font is the risk)
  render/
    template.py         Jinja2 render; injects theme vars incl. the product slot ratio
    shot.py             Playwright capture + the overflow/headroom measurements
  scraper/
    site.py             crawl official site, classify nav, extract name↔image cards
    images.py           download + localise (never leave remote URLs in a card)
    search.py           Bing/Baidu image search for slots the official site cannot fill
  ai/
    client.py           OpenAI-compatible client: retries, cost logging, error translation
    prompts.py          prompt contract (source citations, char budgets, banned style)
    compose.py          one call for copy+facts, then validate and repair over-budget fields
    sources.py          validates that cited URLs came from the crawl; counts characters
    disambiguate.py     brand-name candidates (谷雨 is also a solar term)
    nav_classify.py     model fallback for nav classification
    product_match.py    optional vision model for product↔image pairing
    copy_pack.py        post copy: title / body / tags / CTA
templates/              v2_card.html.j2, v2.css (extracted + dead code removed), editor.js
tools/                  one-off and verification scripts (see below)
runs/<brand>_<stamp>/   one folder per run: plan.json facts.json content.json images/
                        card.html output/ copy.md ai_calls.jsonl report.json
assets/fonts/           202 localised woff2 shards + generated fonts.css
baseline/guyu.json      the "reproduce 谷雨" regression baseline
```

## Core Workflow

```bash
python app.py                                  # workbench at http://localhost:8600 (restart after editing .py)
python -m brandkit.run 谷雨 --site https://www.guyu.com.cn/       # CLI, full pipeline
python -m brandkit.run 谷雨 --site ... --skip-ai                 # structure only, no model calls

python tools/selftest.py                       # 62 assertions, no network, no model
python tools/verify_reproduction.py            # must pass: reproduces the hand-made 谷雨 card
python tools/calibrate_budgets.py              # RE-RUN AFTER ANY LAYOUT CHANGE
python tools/build_v2_css.py                   # regenerate templates/v2.css from the source HTML
python tools/make_guyu_fixture.py              # regenerate the verification fixture
python tools/ui_probe.py                       # browser check of the workbench's async-job buttons (needs app.py up)
```

## Non-obvious rules

- **Never leave a remote URL in a card.** Every image is downloaded into `runs/<id>/images/` first. The four original hand-made templates were 100% remote and two of them used `kimi-web-img.moonshot.cn/img/<domain>/<sha1>` proxy links whose originals are unrecoverable — those cards now risk going blank.
- **Images are pre-cropped to the slot ratio, not CSS-cropped.** `object-fit` cannot be trusted here: the slot and the source rarely share a ratio, and `cover` crops content while `contain` letterboxes. Pre-cropping makes both moot and makes the preview equal the export.
- **Copy budgets are measured, not chosen.** `tools/calibrate_budgets.py` renders at several text lengths and reports the page headroom. Change the layout → re-run it → update `config.yaml`.
- **The overflow signal is "does text cross the page bottom".** Not `scrollHeight > clientHeight` — that is permanently true in this template because `.story-container` heights resolve circularly, and the original card has 122px of "overflow" while looking fine. `measure_text_fit` also returns per-page headroom in px.
- **`localhost`, not `127.0.0.1`.** A system HTTP proxy is configured on this machine whose bypass list contains only `localhost`. `127.0.0.1` requests go through the proxy and come back 502 — this applies to the AI gateway and to the workbench itself. Code that talks to a local endpoint sets `trust_env=False`.
- **Facts must cite a URL that the crawler actually recorded.** `ai/sources.py` rejects anything else. A model-invented URL looks exactly like a real one, so it is discarded and the fact is marked unsourced — and unsourced facts do not reach the card.
- **Product names and images come from the official site, not the model.** The series pages already contain name↔image pairs; the model only supplies page headings, and only when the site gives no series name.
- **One product page = one series.** Pagination happens *inside* a series (`build_product_pages`), never across series: the page heading is the series name, so flattening products from several series and re-chunking by four silently mislabels every page. It looks correct on 谷雨 only because that site has exactly 4 products per series.
- **A placeholder `alt` must never beat real container text.** Brand sites routinely set `alt="main"` on every product image; the name lives in the container's first line. The scraper's card extraction resolves that once, and `assign.is_junk_name` is the second gate — the scraper is the single place that decides preference.
- **A re-crawl rewrites `plan.json` but never touches `content.json`.** The copy (and therefore the rendered deck) keeps the old product structure until 生成文案 is run again — so a re-crawled run renders fewer pages than the plan implies, while the workbench used to say "文案已完成". `GET /api/runs/{id}` reports `content_stale` by comparing the **product-slot sets** of plan vs content, not mtimes (a render rewrites `content.json`, so mtime lies).
- **Some slots are "this must BE a thing", not "this is well-shaped".** `cover_logo`, `cover_hero_1`, `cover_hero_2` are marked `strict` in `SLOT_HINTS`: only images whose text hits a `want` keyword (or that carry the `logo` flag) are eligible, and if none hits, the slot stays empty so the image search fills it. Scoring alone cannot decide this — ratio is worth 5.0 and a keyword hit only 1.5, so a perfectly-shaped product photo outranks any real spokesperson. `story_hero`/`timeline_1` are deliberately *not* strict.
- **A slot's candidates must exclude every image another slot already holds**, and product slots must be offered only images from their own series page. Without both, every product slot shows an identical candidate list (product slots have no scoring keywords), and the user ends up picking the same image twice — which is how "产品图一多是重复的" happens. `assign.image_key` is the identity (source URL sans query **plus** local filename, because hand-picked images have no `src`).
- **Logos are small and their `alt` lies.** `scrape.min_image_px` (300) would drop every header logo — the real 韩束 one is 240px wide — and its `alt` reads "韩束明星产品". So the scraper flags images by **container class/id** (`img.closest('[class*="logo" i]')`), that flag exempts them from the size gate, and `want_hit` accepts it via `accept_flag`.
- **Near-duplicate images must be caught by pixels, not by URL or sha1.** Image search returns the same poster under several URLs, each re-compressed — two genuinely identical spokesperson posters had different sha1s and a mean pixel difference of 1/255. `prepare._fingerprint` (16×16 greyscale) + `_same_picture` is what keeps two hero slots from showing the same photo twice.
- **The user wants clean spokesperson images, not campaign posters.** Search queries say 写真/高清 (never 海报), and `cover_hero_*` carry `prefer_clean`: `prepare._top_edge` measures edge density in the top 18% (headlines/logos live there) and anything above `TEXT_BAND_EDGE` loses 2.5 points with a visible reason. There is no OCR and the vision model is out of credits, so this is a proxy — it catches full posters, not small caption strips.
- **The workbench refuses to run a stage on stale code.** `_stale_code()` compares `app.py` / `config.yaml` / `brandkit/**` mtimes against process start; a mismatch returns 503 with a "restart python app.py" message and shows a header banner. This exists because a crawl was once run on pre-fix logic and produced a wrong plan with no visible symptom. Do **not** rely on `uvicorn --reload` here — on this machine it fired once and then stopped, which is worse than nothing. Watch only those three sources; scanning the whole tree catches scratch scripts and false-positives.
- **The vision model is the one deliberate exception** to the single-model rule (`config.ai.vision_matcher`). It exists because matching 12 product photos to 12 product names by eye is the one place where a generic model cannot do the job at all.
- **Every run dir is a resumable task — there is no separate draft concept.** The workbench lists `runs/*` by directory name, derives progress purely from which artifact files exist (`run_artifacts`), and reattaches via URL hash + `localStorage`. Task state is never held only in browser memory. `JOBS` is an in-process progress bar and must **not** be persisted.
- **Patch paths that don't exist in `content.json` are skipped, never fatal.** `apply_patch` must not raise: a single bad path would otherwise take the whole batch down with it (the file write happens after the loop). The real trigger is a render that rewrites `content.json` with shorter lists while an older `card.html` is still loaded in the iframe.
- **Autosave must land before a render or compose POST.** Both stages snapshot `content.json` at request time and write that snapshot back, so a patch still in flight when they run produces copy that is newer than the images.
- **Out of scope by decision**: the YSL/观夏 template dialects, scraping Xiaohongshu, AI-generating product or logo images, batch queues, publish-time advice, auto-shrinking fonts, task rename/archive, half-finished exports.

## Conventions

- Cards are 600×800 CSS px, screenshotted at `device_scale_factor=2` → 1200×1600 PNG (3:4).
- Every editable element carries `data-emit="dot.path"`; every image carries `data-slot`. The workbench syncs through those two attributes — never through positional anchors like "the second `.story-body`".
- Fonts are localised; a CDN font that silently falls back to a system font would break both the look and pixel regression.
- Run artefacts are JSON on disk at every stage so any stage can be re-run alone. Changing the colours must not require re-crawling.
