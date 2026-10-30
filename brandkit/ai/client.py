"""模型调用客户端。

几个刻意的设计：

* **用主机名 localhost，不用 127.0.0.1。** 本机的网关在 127.0.0.1 上返回 502，
  localhost 才通。这个坑踩过一次，写死在默认值里。
* **上游错误原样透传，所以要翻译。** 网关会把 `insufficient_credits` 包成一个
  看起来像"代理挂了"的 502。不翻译的话，你会去查网络，而真正的问题是余额。
* **每次调用都记账**（模型、token、花费）。被余额咬过一次就该知道钱花在哪。
* **JSON 输出要能容错。** 小模型经常在 JSON 外面裹一层 ```json 或者加一句解释，
  直接 json.loads 会炸；所以先剥壳再解析，还失败就带上原始输出报错。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ..config import Config


class AIError(RuntimeError):
    """模型调用失败的通用异常。"""


class InsufficientCredits(AIError):
    """网关余额不足。这不是网络问题，充钱或换 provider 才能解决。"""


class ModelUnavailable(AIError):
    """模型本身不可用（下架、无权限、上游 5xx）。"""


class BudgetExceeded(AIError):
    """单次运行内的调用次数超上限。防止 prompt 写错导致反复烧钱。"""


_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def extract_json(text: str) -> Any:
    """从模型输出里捞出 JSON。

    依次尝试：整体解析 → 去掉 ``` 围栏 → 从**第一个**括号起做平衡匹配。

    只从第一个括号起算，不到处找片段：输出被 max_tokens 截断时，正文里的
    某个内层数组（比如 `"sources": [0, 2, 3]`）本身是完整的，若到处扫描就会
    把它当成结果返回——那是个静默的错误答案，比直接报错危险得多。
    """
    text = (text or "").strip()
    if not text:
        raise AIError("模型返回了空内容")

    for candidate in (text, *(m.group(1).strip() for m in _JSON_FENCE.finditer(text))):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass

    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        raise AIError(f"模型输出里没有 JSON 起点，原文前 300 字：{text[:300]}")

    start = min(starts)
    depth = 0
    in_str = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : i + 1])
                except json.JSONDecodeError as exc:
                    raise AIError(
                        f"模型输出的 JSON 解析失败（{exc.msg}，位置 {exc.pos}），"
                        f"原文前 300 字：{text[:300]}"
                    ) from exc

    raise AIError(
        "模型输出没结束就被截断了（括号不闭合）。"
        "多半是 max_tokens 不够——提高它，或把要它输出的字段减少。"
        f"原文前 300 字：{text[:300]}"
    )


@dataclass
class AIClient:
    """OpenAI 兼容接口的最小客户端。"""

    base_url: str
    token: str
    model: str
    timeout: float = 180.0
    max_retries: int = 3
    log_path: Path | None = None
    max_calls: int = 40
    calls: list[dict] = field(default_factory=list)
    last_finish_reason: str | None = None
    _client: httpx.Client | None = None

    @classmethod
    def from_config(cls, cfg: Config, *, log_path: Path | None = None) -> "AIClient":
        return cls(
            base_url=str(cfg.ai.base_url).rstrip("/"),
            token=str(cfg.ai.token),
            model=str(cfg.ai.model),
            timeout=float(cfg.ai.timeout),
            max_retries=int(cfg.ai.max_retries),
            log_path=log_path,
            max_calls=int(cfg.ai.max_calls_per_run),
        )

    # --- 底层 ---
    def _http(self) -> httpx.Client:
        if self._client is None:
            # 本机端点必须绕开系统代理。
            #
            # 这台机器配了系统代理（http://127.0.0.1:56666），httpx 默认会走它，
            # 而代理的绕过名单里有 localhost、没有 127.0.0.1。所以
            #   http://127.0.0.1:3123/...  -> 被送去代理 -> 502
            #   http://localhost:3123/...  -> 命中绕过名单 -> 直连 -> 200
            # 这不是网关的毛病，是代理配置。曾经把这当成"网关的怪癖"记了下来，
            # 结果在别的地方又踩了一次。
            # 远程 provider 仍然要代理（否则可能连不上），所以按地址判断。
            local = self._is_local(self.base_url)
            self._client = httpx.Client(
                timeout=self.timeout,
                trust_env=not local,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                },
            )
        return self._client

    @staticmethod
    def _is_local(url: str) -> bool:
        try:
            host = (httpx.URL(url).host or "").lower()
        except Exception:
            return False
        return host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local")

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> "AIClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _translate_error(self, status: int, body: str, model: str) -> AIError:
        low = body.lower()
        if "insufficient_credits" in low or "insufficient balance" in low:
            balance = re.search(r'"current_balance"\s*:\s*([0-9.]+)', body)
            return InsufficientCredits(
                "模型网关余额不足，这次调用没花钱但也没结果。"
                f"当前余额 {balance.group(1) if balance else '未知'}。"
                "两条路：给网关充值，或在 ccswitch 里切到有额度的 provider"
                "（DeepSeek 官方等），无需改代码。"
            )
        if status == 404 or "model_not_found" in low:
            return ModelUnavailable(f"模型 {model} 不存在或不可用")
        if "empty response content" in low:
            return AIError(
                f"{model} 返回了空内容。这个模型是推理型的，会先把 token 花在思考上——"
                "max_tokens 给太小就会只剩空串。提到 2000 以上再试。"
            )
        if status == 429:
            return AIError(f"被限流（429）：{body[:200]}")
        return AIError(f"模型调用失败 HTTP {status}（{model}）：{body[:300]}")

    def _log(self, entry: dict) -> None:
        self.calls.append(entry)
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # --- 上层 ---
    def list_models(self) -> list[str]:
        """网关支持的模型 id（OpenAI 兼容的 GET /models）。

        给工作台的模型选择器用。网关没起、没实现该端点、或返回形状不对都抛
        AIError——界面据此降级成"手填模型名"，不能因为列不出模型就不让换。
        """
        url = f"{self.base_url}/models"
        try:
            resp = self._http().get(url)
        except httpx.HTTPError as exc:
            raise AIError(f"连不上模型网关 {self.base_url}：{exc}") from exc
        if resp.status_code != 200:
            raise AIError(f"网关 /models 返回 HTTP {resp.status_code}：{resp.text[:200]}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise AIError(f"网关 /models 返回的不是 JSON：{resp.text[:200]}") from exc
        items = payload.get("data") if isinstance(payload, dict) else payload
        ids = sorted({
            str(item.get("id")).strip()
            for item in (items or [])
            if isinstance(item, dict) and item.get("id")
        })
        return ids

    def chat(
        self,
        messages: list[dict],
        *,
        model: str | None = None,
        json_mode: bool = False,
        temperature: float = 0.3,
        max_tokens: int = 4096,
        stage: str = "unknown",
    ) -> str:
        """发一次对话补全，返回文本。json_mode 只影响提示方式。"""
        if len(self.calls) >= self.max_calls:
            raise BudgetExceeded(
                f"本次运行已调用 {len(self.calls)} 次模型，超过上限 {self.max_calls}。"
                "多半是某个环节在反复重试——检查 prompt 或提高 config.ai.max_calls_per_run。"
            )

        use_model = model or self.model
        payload: dict[str, Any] = {
            "model": use_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        last_error: AIError | None = None
        for attempt in range(1, self.max_retries + 1):
            started = time.time()
            try:
                resp = self._http().post(f"{self.base_url}/chat/completions", json=payload)
            except httpx.HTTPError as exc:
                last_error = AIError(f"网络错误：{exc}")
                self._log({"stage": stage, "model": use_model, "ok": False,
                           "attempt": attempt, "error": str(exc)})
            else:
                elapsed = round(time.time() - started, 2)
                if resp.status_code == 200:
                    data = resp.json()
                    usage = data.get("usage") or {}
                    choice = (data.get("choices") or [{}])[0]
                    text = (choice.get("message") or {}).get("content") or ""
                    # finish_reason=length 说明被 max_tokens 截断了。必须记下来，
                    # 否则下游只会看到"JSON 解析失败"，白花时间猜。
                    self.last_finish_reason = choice.get("finish_reason")
                    self._log({
                        "stage": stage, "model": use_model, "ok": True, "attempt": attempt,
                        "seconds": elapsed,
                        "finish_reason": self.last_finish_reason,
                        "prompt_tokens": usage.get("prompt_tokens"),
                        "completion_tokens": usage.get("completion_tokens"),
                        "cost": usage.get("cost"),
                        # 留一段原文：prompt 调不顺时，只有它能告诉你模型到底写了什么
                        "raw_head": text[:400],
                    })
                    return text
                last_error = self._translate_error(resp.status_code, resp.text, use_model)
                self._log({"stage": stage, "model": use_model, "ok": False, "attempt": attempt,
                           "status": resp.status_code, "seconds": elapsed,
                           "error": str(last_error)[:300]})
                # 余额问题和模型不存在，重试没有意义
                if isinstance(last_error, (InsufficientCredits, ModelUnavailable)):
                    raise last_error
            if attempt < self.max_retries:
                time.sleep(min(2 ** attempt, 8))

        raise last_error or AIError("调用失败且没有更多信息")

    def chat_json(self, messages: list[dict], *, expect: type | None = dict, **kwargs: Any) -> Any:
        """要 JSON。expect 用来卡形状——形状不对时报错要带上原文，否则没法调 prompt。"""
        text = self.chat(messages, json_mode=True, **kwargs)
        if self.last_finish_reason == "length":
            cap = kwargs.get("max_tokens")
            raise AIError(
                f"模型输出被 max_tokens 截断了（上限 {cap}），JSON 不完整。"
                "两条路：把 max_tokens 调大，或让它少输出几个字段。"
                f"原文开头：{text[:200]}"
            )
        parsed = extract_json(text)
        if expect is not None and not isinstance(parsed, expect):
            kinds = "或".join(t.__name__ for t in (expect if isinstance(expect, tuple) else (expect,)))
            raise AIError(
                f"模型返回的是 {type(parsed).__name__}，期望 {kinds}。原文前 300 字：{text[:300]}"
            )
        return parsed

    def vision_json(self, prompt: str, image_data_urls: list[str], **kwargs: Any) -> Any:
        """带图的调用。只给视觉配对用——全流程唯一的第二个模型。"""
        content: list[dict] = [{"type": "text", "text": prompt}]
        for url in image_data_urls:
            content.append({"type": "image_url", "image_url": {"url": url}})
        return self.chat_json([{"role": "user", "content": content}], **kwargs)

    def usage_summary(self) -> dict:
        ok = [c for c in self.calls if c.get("ok")]
        failed = [c for c in self.calls if not c.get("ok")]
        cost = sum(c.get("cost") or 0 for c in ok)
        return {
            "calls": len(self.calls),
            "succeeded": len(ok),
            "failed": len(failed),
            "prompt_tokens": sum(c.get("prompt_tokens") or 0 for c in ok),
            "completion_tokens": sum(c.get("completion_tokens") or 0 for c in ok),
            "cost_usd": round(cost, 6),
            "by_stage": {
                s: sum(1 for c in ok if c.get("stage") == s)
                for s in {c.get("stage") for c in ok}
            },
        }
