"""多供应商 LLM 客户端 — 统一的对话接口，支持 OpenAI 兼容和 Anthropic 供应商。

使用示例::

    from core.llm_client import LLMClient

    # 使用默认配置（config.yaml 中指定的 default.provider / default.model）
    client = LLMClient()
    reply = client.chat(messages=[{"role": "user", "content": "你好"}])

    # 临时切换到其他供应商
    reply = client.chat(messages=messages, provider="anthropic", model="claude-sonnet-4-5")

    # 简单文本生成
    text = client.chat_simple("解释什么是 Agent")
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import random
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

# 允许直接运行此文件
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.llm_config import (
    LLMConfig,
    ProviderConfig,
    get_config,
)


# ======================================================================
# 统一内部格式 — assistant message dict
# ======================================================================
# 所有 Provider 的 chat() 方法必须返回此格式：
# {
#     "role": "assistant",
#     "content": str,
#     "usage": {"total_tokens": int, "prompt_tokens": int, "completion_tokens": int},
#     "tool_calls": [...] | None,        # 可选
#     "reasoning_content": str | None,   # 可选（DeepSeek-R1 等推理模型）
# }
# ======================================================================


# ======================================================================
# 响应格式修复 — 兜底模型返回格式不规范的情况
# ======================================================================

_JSON_REPAIR_PATTERNS: list[tuple[str, tuple[str, str]]] = [
    # (name, (pattern, replacement))
    ("trailing comma before }", (r",\s*(\})", r"\1")),  # {"a":1,} → {"a":1}
    ("trailing comma before ]", (r",\s*(\])", r"\1")),  # [1,] → [1]
    ("single quotes", ("'", '"')),                       # 'key' → "key"
]


def _repair_json_string(raw: str) -> str:
    """尽力修复一个畸形的 JSON 字符串，失败则返回 '{}'。"""
    if not raw or not raw.strip():
        return "{}"

    s = raw.strip()
    # 截断到最后一个合法闭合的 `}`
    depth = 0
    last_valid_pos = -1
    for i, ch in enumerate(s):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                last_valid_pos = i
                break
    if last_valid_pos > 0:
        s = s[:last_valid_pos + 1]

    # 尝试直接解析
    try:
        json.loads(s)
        return s
    except json.JSONDecodeError:
        pass

    # 应用修复模式
    for _name, (pattern, repl) in _JSON_REPAIR_PATTERNS:
        s = re.sub(pattern, repl, s)

    # 最终尝试
    try:
        json.loads(s)
        return s
    except json.JSONDecodeError:
        return "{}"


def _repair_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """修复 LLM 返回的不规范 tool_calls。

    常见问题：
    - arguments 是 dict 而不是 JSON 字符串
    - arguments 是非法 JSON
    - 缺少 id
    - function 嵌套缺失
    """
    repaired: list[dict[str, Any]] = []
    for i, tc in enumerate(tool_calls):
        # 1. function 嵌套缺失但在顶层有 name → 补全
        if "function" not in tc and "name" in tc:
            tc = {
                "id": tc.get("id", ""),
                "type": tc.get("type", "function"),
                "function": {
                    "name": tc.get("name", ""),
                    "arguments": tc.get("arguments", "{}"),
                },
            }

        func = tc.get("function", {})
        if not isinstance(func, dict):
            func = {}
            tc["function"] = func

        # 2. arguments 标准化
        args = func.get("arguments", {})
        if isinstance(args, dict):
            args = json.dumps(args, ensure_ascii=False)
        elif not isinstance(args, str):
            args = "{}"

        # 尝试解析；失败则修复
        try:
            json.loads(args)
        except (json.JSONDecodeError, TypeError):
            args = _repair_json_string(args)

        func["arguments"] = args

        # 3. id 缺失或为空 → 生成 fallback id
        if not tc.get("id") or not str(tc.get("id", "")).strip():
            tc["id"] = f"call_fallback_{i}"

        repaired.append(tc)

    return repaired


def _usage_field(raw: Any, key: str) -> Any:
    """从供应商的 usage 对象里取字段。SDK 有时给 pydantic 对象，有时给 dict。"""
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw.get(key)
    return getattr(raw, key, None)


def _cache_usage_fields(raw: Any) -> dict[str, int]:
    """从原始 usage 里捞出「前缀缓存」的命中数。

    ## 为什么必须单独捞

    下面两处构建 `usage` 时只保留了 total / prompt / completion 三个键，
    供应商多给的字段全部被丢掉 —— 于是「这次调用有多少输入其实命中了
    前缀缓存」从来没被记录过。而这个数字恰好决定一个结论：

        16 个工具的 schema 是 8781 字符（≈2927 token），占 58 题主实验
        单次平均输入（13610 token）的 **21.5%**，而且每次请求都要重发。
        但静态前缀如果每次命中缓存，DeepSeek 按 1/10 计费、Anthropic 按
        0.1x 计费 —— 那「砍工具省 6% 原始 token」省下来的钱几乎为零，
        砍它的动机就只剩「省上下文窗口、少干扰模型」。
        反过来，如果命中率很低，schema 就是实打实的现金成本。

    换句话说：不量这个，就没法判断工具精简到底值不值得。

    三家命名都不一样，全认：
        DeepSeek 原生   prompt_cache_hit_tokens / prompt_cache_miss_tokens
        OpenAI 兼容     prompt_tokens_details.cached_tokens
        Anthropic       cache_read_input_tokens / cache_creation_input_tokens

    一个都取不到就返回空 dict —— 表示**该供应商不报**，
    而不是「命中 0」。这两件事必须分得开，否则统计出来的命中率是假的。
    """
    out: dict[str, int] = {}

    hit = _usage_field(raw, "prompt_cache_hit_tokens")
    miss = _usage_field(raw, "prompt_cache_miss_tokens")
    if hit is None:
        details = _usage_field(raw, "prompt_tokens_details")
        hit = _usage_field(details, "cached_tokens")
    if hit is None:
        hit = _usage_field(raw, "cache_read_input_tokens")

    if hit is not None:
        out["cache_hit_tokens"] = int(hit)
        out["cache_miss_tokens"] = int(miss) if miss is not None else 0
    elif miss is not None:
        out["cache_miss_tokens"] = int(miss)

    return out


def _repair_assistant_message(msg: dict[str, Any]) -> dict[str, Any]:
    """修复 LLM 返回的 assistant message，确保字段完整性。

    下游代码（memory.py, executor.py）依赖这些字段，缺了会崩。
    """
    if msg is None or not isinstance(msg, dict):
        return {
            "role": "assistant",
            "content": "",
            "usage": {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0},
        }

    # content
    if msg.get("content") is None:
        msg["content"] = ""

    # role
    if not msg.get("role"):
        msg["role"] = "assistant"

    # usage
    usage = msg.get("usage")
    if usage is None or not isinstance(usage, dict):
        msg["usage"] = {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}
    else:
        usage.setdefault("total_tokens", 0)
        usage.setdefault("prompt_tokens", 0)
        usage.setdefault("completion_tokens", 0)

    # tool_calls
    tool_calls = msg.get("tool_calls")
    if tool_calls and isinstance(tool_calls, list):
        msg["tool_calls"] = _repair_tool_calls(tool_calls)

    return msg


# ======================================================================
# Provider 基类
# ======================================================================

class BaseProvider(ABC):
    """LLM 供应商抽象基类。"""

    def __init__(self, config: ProviderConfig) -> None:
        self.config = config

    @abstractmethod
    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str | None = None,
        model: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """发送消息并返回统一格式的 assistant message dict。"""
        ...

    def chat_simple(self, prompt: str, model: str | None = None, **kwargs: Any) -> str:
        """简单文本生成：输入字符串，返回字符串。"""
        result = self.chat(
            messages=[{"role": "user", "content": prompt}],
            model=model,
            **kwargs,
        )
        return result.get("content", "")

    def _max_retries(self) -> int:
        return max(0, int(self.config.extra.get("max_retries", 3)))

    def _retry_wait(self) -> float:
        return max(0.1, float(self.config.extra.get("retry_wait", 1.0)))

    def _request_timeout(self) -> float:
        """单次 HTTP 请求的超时（秒）。

        必须显式设置：SDK 默认超时是 600s，且它自己还会重试 2 次 ——
        一次卡死的请求会被放大成 ~30 分钟，中间一条日志都没有。
        评测里这意味着一个任务就能把整轮跑挂住。
        """
        return max(1.0, float(self.config.extra.get("timeout", 300)))

    def _should_retry(self, exc: Exception) -> bool:
        """判断一个异常是否值得重试。"""
        # --- openai 异常 ---
        openai_module = sys.modules.get("openai")
        if openai_module:
            from openai import (
                APIConnectionError,
                APITimeoutError,
                InternalServerError,
                RateLimitError,
                AuthenticationError,
                BadRequestError,
            )
            if isinstance(exc, (APIConnectionError, APITimeoutError, InternalServerError, RateLimitError)):
                return True
            if isinstance(exc, (AuthenticationError, BadRequestError)):
                return False

        # --- anthropic 异常 ---
        anthropic_module = sys.modules.get("anthropic")
        if anthropic_module:
            # 泛型 catch：任何看起来像 Anthropic 的异常
            exc_name = type(exc).__name__
            exc_module = type(exc).__module__ or ""
            if "anthropic" in exc_module.lower():
                if exc_name in ("APIConnectionError", "APITimeoutError", "RateLimitError"):
                    return True
                # APIStatusError
                status = getattr(exc, "status_code", None)
                if status is not None:
                    if status >= 500:
                        return True
                    if 400 <= status < 500 and status != 429:
                        return False
                    if status == 429:
                        return True

        # --- 通用网络 / 超时异常 ---
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return True

        # 其他异常不重试
        return False

    @staticmethod
    def _jitter(base: float, attempt: int, cap: float = 60.0) -> float:
        """指数退避 + 随机抖动。"""
        delay = base * (2 ** attempt) * random.uniform(0.5, 1.5)
        return min(delay, cap)

    def _call_with_retry(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """用重试包装一次 LLM API 调用。

        Args:
            fn: 一个 bound 函数，调用时抛出异常表示失败
        Returns:
            fn 的返回值
        Raises:
            最后一次尝试的异常（不可重试的类型直接抛出）
        """
        from core.request_budget import RequestBudgetExceeded, request_budget

        budget = request_budget.get()
        max_retries = self._max_retries()
        wait = self._retry_wait()
        last_exc: Exception | None = None

        for attempt in range(max_retries + 1):
            try:
                return fn(*args, **kwargs)
            except RequestBudgetExceeded:
                raise
            except Exception as exc:
                last_exc = exc
                if not self._should_retry(exc):
                    raise

                if attempt < max_retries:
                    delay = self._jitter(wait, attempt)
                    if budget is not None:
                        remaining = budget.remaining(delay + 0.25)
                        budget.emit("retry_wait", request_id=budget.next_id, delay_seconds=delay,
                                    remaining_seconds=remaining)
                    print(
                        f"[Retry {attempt + 1}/{max_retries}] "
                        f"{type(exc).__name__}: {exc} — "
                        f"waiting {delay:.1f}s",
                        file=sys.stderr,
                    )
                    time.sleep(delay)

        # 重试次数用完
        raise last_exc  # type: ignore[misc]

    def _is_provider_error(self, exc: Exception) -> bool:
        """判断异常是否是供应商级别的（换模型也没用，不应降级）。

        True → 认证失败 / Key 错误，所有模型都通不过，不降级直接抛
        False → 可能是模型级问题（宕机/不存在/超载），该降级到下一个模型
        """
        openai_module = sys.modules.get("openai")
        if openai_module:
            from openai import AuthenticationError
            if isinstance(exc, AuthenticationError):
                return True

        # anthropic
        exc_module = type(exc).__module__ or ""
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return False
        if "anthropic" in exc_module.lower():
            status = getattr(exc, "status_code", None)
            if status in (401, 403):
                return True

        return False

    def _build_fallback_models(self, resolved_model: str) -> list[str]:
        """构建模型降级链：当前模型优先，其余按 config.models 顺序跟随。

        例如 config.models = [A, B, C], resolved_model = B
        → 返回 [B, A, C]（B 排第一，其余保持原序，去重）

        `OPENCLAW_NO_MODEL_FALLBACK=1` 时只返回起始模型。评测必须一题一个
        模型：降级会让同一批结果混用不同模型，而报告只记起始模型，事后
        分不清哪一行换过模型。失败重试（同模型）不受这个开关影响。
        """
        if _env_flag("OPENCLAW_NO_MODEL_FALLBACK"):
            return [resolved_model]

        all_models = self.config.models
        if not all_models:
            return [resolved_model]

        # resolved_model 排最前，其余按原序追加并去重
        seen = {resolved_model}
        chain = [resolved_model]
        for m in all_models:
            if m not in seen:
                seen.add(m)
                chain.append(m)
        return chain

    def _call_with_model_fallback(
        self,
        call_fn: Any,
        kwargs_factory: Any,
        resolved_model: str,
    ) -> Any:
        """模型级降级调用：单模型重试耗尽后自动切换到下一个模型。

        Args:
            call_fn: 底层 API 方法（如 client.chat.completions.create）
            kwargs_factory: (model: str) -> dict，给定模型名返回完整的请求 kwargs
            resolved_model: 用户请求的起始模型
        Returns:
            call_fn 的返回值
        Raises:
            所有模型都失败时的最后一个异常
        """
        from core.request_budget import RequestBudgetExceeded, request_budget

        budget = request_budget.get()
        chain = self._build_fallback_models(resolved_model)
        last_exc: Exception | None = None
        tried: list[str] = []

        for model_name in chain:
            tried.append(model_name)
            kwargs = kwargs_factory(model_name)
            attempt = 0

            def invoke():
                nonlocal attempt
                if budget is None:
                    return call_fn(**kwargs)
                attempt += 1
                timeout = kwargs.get("timeout")
                configured = self._request_timeout()
                if type(timeout) in (int, float) and timeout > 0:
                    configured = min(configured, timeout)
                return budget.call(call_fn, kwargs, self.config.name, attempt, configured)

            try:
                return self._call_with_retry(invoke)
            except RequestBudgetExceeded:
                raise
            except Exception as exc:
                # 供应商级错误（401/403）：换模型也没用，直接抛出
                if self._is_provider_error(exc):
                    raise
                # 模型级错误（宕机/不存在/超载）→ 降级到下一个模型
                last_exc = exc
                if model_name != chain[-1]:
                    print(
                        f"[Fallback] {model_name} 失败 ({type(exc).__name__})，"
                        f"切换至 {chain[chain.index(model_name) + 1]} — "
                        f"已尝试: {', '.join(tried)}",
                        file=sys.stderr,
                    )

        raise last_exc  # type: ignore[misc]


# ======================================================================
# OpenAI 兼容 Provider
# ======================================================================

def _env_flag(name: str) -> bool:
    """环境变量开关：1 / true / yes / on 为开，其余（含未设置）为关。"""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _thinking_disabled() -> bool:
    """是否通过环境变量关闭推理模型的 thinking。

    为什么需要这个开关：
      reasoning 模型的输出预算先花在 reasoning_content 上。这类端点实测
      ~5 token/s，2048 的输出上限还没走完思考就被截断，content 为空 ——
      看上去像「模型不会做」，其实是 harness 的截断。
      对比评测里把它关掉，两臂跑同一种模式，量到的才是 agent 的差异。
    """
    return _env_flag("OPENCLAW_DISABLE_THINKING")


class OpenAICompatProvider(BaseProvider):
    """封装 OpenAI 兼容 API（DeepSeek / Kimi / 智谱 / OpenAI 等）。

    直接使用 openai SDK，响应已是统一内部格式，无需转换。
    """

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str | None = None,
        model: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        from openai import OpenAI

        resolved_model = model or self.config.resolve_model()

        # 组装消息列表
        msgs = [{k: v for k, v in message.items() if k != "responses_output"} for message in messages]
        if system_prompt:
            msgs = [{"role": "system", "content": system_prompt}, *msgs]

        client = OpenAI(
            api_key=self.config.api_key,
            base_url=self.config.base_url,
            timeout=self._request_timeout(),
            # 重试统一交给 _call_with_retry：SDK 内部重试不打印日志，
            # 会把「一次失败」变成「静默等 30 分钟」，掩盖真实状态。
            max_retries=0,
        )

        def _build_kwargs(m: str) -> dict[str, Any]:
            kw: dict[str, Any] = {"model": m, "messages": msgs}
            if tools:
                kw["tools"] = tools
                kw["tool_choice"] = "auto"
            kw.update(kwargs)
            if m == "gpt-6-sol" and (tools or _thinking_disabled()):
                # GPT-6 Sol supports Chat Completions function calls at effort "none".
                kw.setdefault("reasoning_effort", "none")
            elif _thinking_disabled():
                extra_body = dict(kw.get("extra_body") or {})
                template_kwargs = dict(extra_body.get("chat_template_kwargs") or {})
                template_kwargs["enable_thinking"] = False
                extra_body["chat_template_kwargs"] = template_kwargs
                kw["extra_body"] = extra_body
            return kw

        response = self._call_with_model_fallback(
            client.chat.completions.create, _build_kwargs, resolved_model,
        )
        message = response.choices[0].message

        # 构建统一格式
        result: dict[str, Any] = {
            "role": "assistant",
            "content": message.content or "",
            "usage": {
                "total_tokens": response.usage.total_tokens if response.usage else 0,
                "prompt_tokens": response.usage.prompt_tokens if response.usage else 0,
                "completion_tokens": response.usage.completion_tokens if response.usage else 0,
                # 前缀缓存命中数（供应商不报时这个键不存在，见 _cache_usage_fields）
                **_cache_usage_fields(response.usage),
            },
        }

        # 推理内容（DeepSeek-R1 / Kimi-K2 等模型）
        reasoning_content = getattr(message, "reasoning_content", None)
        if reasoning_content:
            result["reasoning_content"] = reasoning_content

        # 工具调用
        if message.tool_calls:
            result["tool_calls"] = [
                tc.model_dump() if hasattr(tc, "model_dump") else dict(tc)
                for tc in message.tool_calls
            ]

        return _repair_assistant_message(result)


# ======================================================================
# OpenAI Responses API
# ======================================================================

class OpenAIResponsesProvider(BaseProvider):
    """Use the agent's local conversation and executor with stateless Responses requests."""

    @staticmethod
    def _input(messages):
        items = []
        for message in messages:
            role = message["role"]
            content = message.get("content") or ""
            if role == "assistant" and message.get("responses_output"):
                # Replay native items in order, including encrypted reasoning and message phase.
                items.extend(message["responses_output"])
            elif role == "tool":
                items.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": content})
            else:
                calls = message.get("tool_calls") or []
                if content or not calls:
                    items.append({"role": role, "content": content})
                for call in calls:  # Also accept history saved by the Chat Completions provider.
                    items.append({"type": "function_call", "call_id": call["id"],
                                  "name": call["function"]["name"], "arguments": call["function"]["arguments"]})
        return items

    def chat(self, messages, tools=None, system_prompt=None, model=None, **kwargs):
        from openai import OpenAI

        client = OpenAI(api_key=self.config.api_key, base_url=self.config.base_url,
                        timeout=self._request_timeout(), max_retries=0)
        history = [{"role": "system", "content": system_prompt}, *messages] if system_prompt else messages
        params = {"input": self._input(history), "store": False, "include": ["reasoning.encrypted_content"]}
        effort = kwargs.pop("reasoning_effort", self.config.extra.get("reasoning_effort"))
        if effort:
            params["reasoning"] = {"effort": effort}
        if tools:
            params["tools"] = [{"type": "function", "strict": False, **tool["function"]} for tool in tools]
        if "max_tokens" in kwargs:
            params["max_output_tokens"] = kwargs.pop("max_tokens")
        params.update(kwargs)
        response = self._call_with_model_fallback(
            client.responses.create, lambda m: {**params, "model": m}, self.config.resolve_model(model))
        if response.status != "completed":
            raise RuntimeError(f"OpenAI response {response.id} ended with status {response.status}: "
                               f"{response.error or response.incomplete_details}")

        output = [item.model_dump(mode="json", exclude_unset=True) for item in response.output]
        usage = response.usage
        counts = {"total_tokens": usage.total_tokens, "prompt_tokens": usage.input_tokens,
                  "completion_tokens": usage.output_tokens} if usage else {}
        if usage and usage.input_tokens_details:
            hit = usage.input_tokens_details.cached_tokens
            counts.update(cache_hit_tokens=hit, cache_miss_tokens=usage.input_tokens - hit)
        calls = [{"id": item["call_id"], "type": "function",
                  "function": {"name": item["name"], "arguments": item["arguments"]}}
                 for item in output if item["type"] == "function_call"]
        texts = [part.get("text") or part.get("refusal", "") for item in output if item["type"] == "message"
                 for part in item["content"]]
        result = {"role": "assistant", "content": "".join(texts), "usage": counts, "responses_output": output}
        if calls:
            result["tool_calls"] = calls
        return _repair_assistant_message(result)


# ======================================================================
# Anthropic Provider
# ======================================================================

class AnthropicProvider(BaseProvider):
    """封装 Anthropic Messages API。

    负责 OpenAI 格式 ↔ Anthropic 格式的双向转换：
    - 请求：OpenAI messages → Anthropic messages + system
    - 请求：OpenAI tools → Anthropic tools
    - 响应：Anthropic content blocks → 统一内部格式
    """

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str | None = None,
        model: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        import anthropic

        resolved_model = model or self.config.resolve_model()

        # ---- 转换请求 ----
        system_text, anthropic_messages = self._convert_messages(messages, system_prompt)
        anthropic_tools = self._convert_tools(tools) if tools else None

        client = anthropic.Anthropic(
            api_key=self.config.api_key,
            base_url=self.config.base_url if self.config.base_url else None,
            timeout=self._request_timeout(),
            max_retries=0,          # 同上：重试由 _call_with_retry 负责并会打日志
        )

        max_tok = kwargs.pop("max_tokens", 4096)

        def _build_kwargs(m: str) -> dict[str, Any]:
            kw: dict[str, Any] = {
                "model": m,
                "messages": anthropic_messages,
                "max_tokens": max_tok,
            }
            if system_text:
                kw["system"] = system_text
            if anthropic_tools:
                kw["tools"] = anthropic_tools
            kw.update(kwargs)
            return kw

        response = self._call_with_model_fallback(
            client.messages.create, _build_kwargs, resolved_model,
        )

        # ---- 转换响应 ----
        return _repair_assistant_message(self._convert_response(response))

    # ------------------------------------------------------------------
    # 格式转换：请求方向
    # ------------------------------------------------------------------

    @staticmethod
    def _convert_messages(
        messages: list[dict[str, Any]],
        system_prompt: str | None,
    ) -> tuple[str, list[dict[str, Any]]]:
        """OpenAI 消息列表 → (system_text, anthropic_messages)。"""
        system_parts: list[str] = []
        if system_prompt:
            system_parts.append(system_prompt)

        anthropic_msgs: list[dict[str, Any]] = []

        for msg in messages:
            role = msg.get("role", "user")

            if role == "system":
                system_parts.append(msg.get("content", ""))
                continue

            if role == "user":
                anthropic_msgs.append({"role": "user", "content": msg.get("content", "")})

            elif role == "assistant":
                content_blocks: list[dict[str, Any]] = []
                text = msg.get("content", "")
                if text:
                    content_blocks.append({"type": "text", "text": text})

                for tc in msg.get("tool_calls", []) or []:
                    func = tc.get("function", {})
                    arguments = func.get("arguments", "{}")
                    if isinstance(arguments, str):
                        try:
                            arguments = json.loads(arguments)
                        except json.JSONDecodeError:
                            arguments = {}
                    content_blocks.append({
                        "type": "tool_use",
                        "id": tc.get("id", ""),
                        "name": func.get("name", ""),
                        "input": arguments,
                    })

                anthropic_msgs.append({"role": "assistant", "content": content_blocks})

            elif role == "tool":
                anthropic_msgs.append({
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": msg.get("tool_call_id", ""),
                        "content": msg.get("content", ""),
                    }],
                })

        return "\n\n".join(system_parts), anthropic_msgs

    @staticmethod
    def _convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """OpenAI 工具定义 → Anthropic 工具定义。

        OpenAI:  {"type":"function", "function":{"name":"...", "description":"...", "parameters":{...}}}
        Anthropic: {"name":"...", "description":"...", "input_schema":{...}}
        """
        result = []
        for t in tools:
            func = t.get("function", t)
            result.append({
                "name": func.get("name", ""),
                "description": func.get("description", ""),
                "input_schema": func.get("parameters", func.get("input_schema", {})),
            })
        return result

    # ------------------------------------------------------------------
    # 格式转换：响应方向
    # ------------------------------------------------------------------

    @staticmethod
    def _convert_response(response: Any) -> dict[str, Any]:
        """Anthropic 响应 → 统一内部格式。"""
        content_str = ""
        tool_calls: list[dict[str, Any]] = []

        for block in response.content:
            if block.type == "text":
                content_str += block.text
            elif block.type == "tool_use":
                tool_calls.append({
                    "id": block.id,
                    "type": "function",
                    "function": {
                        "name": block.name,
                        "arguments": json.dumps(block.input, ensure_ascii=False),
                    },
                })

        result: dict[str, Any] = {
            "role": "assistant",
            "content": content_str,
            "usage": {
                "total_tokens": response.usage.input_tokens + response.usage.output_tokens,
                "prompt_tokens": response.usage.input_tokens,
                "completion_tokens": response.usage.output_tokens,
                **_cache_usage_fields(response.usage),
            },
        }

        if tool_calls:
            result["tool_calls"] = tool_calls

        return result


# ======================================================================
# LLMClient — 统一门面
# ======================================================================

class LLMClient:
    """多供应商 LLM 客户端。

    使用示例::

        # 使用默认配置
        client = LLMClient()

        # 指定 config
        client = LLMClient(config=LLMConfig.from_yaml())

        # 切换供应商
        client.chat(messages, provider="kimi", model="kimi-k2.5")
    """

    # provider kind → provider class 注册表
    _PROVIDER_CLASSES: dict[str, type[BaseProvider]] = {
        "openai-compatible": OpenAICompatProvider,
        "openai-responses": OpenAIResponsesProvider,
        "anthropic": AnthropicProvider,
    }

    def __init__(self, config: LLMConfig | None = None) -> None:
        self.config = config or get_config()
        self._providers: dict[str, BaseProvider] = {}  # 按需创建并缓存
        # Token 消耗统计
        self._accumulator: dict[str, list[dict[str, Any]]] = {}  # {tier: [{provider, model, prompt, completion}, ...]}

    @property
    def supports_responses_schema(self) -> bool:
        """Whether the default chat provider accepts Responses API text.format."""
        return self.config.get_provider().kind == "openai-responses"

    def _get_provider(self, name: str | None = None) -> BaseProvider:
        """获取（或创建并缓存）指定供应商的 provider 实例。"""
        provider_config = self.config.get_provider(name)

        if provider_config.name not in self._providers:
            provider_cls = self._PROVIDER_CLASSES.get(provider_config.kind)
            if provider_cls is None:
                raise ValueError(
                    f"不支持的供应商类型 '{provider_config.kind}'（供应商 '{provider_config.name}'）。"
                    f"支持的类型：{', '.join(self._PROVIDER_CLASSES)}"
                )
            self._providers[provider_config.name] = provider_cls(provider_config)

        return self._providers[provider_config.name]

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        tier: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """发送消息并返回统一格式的 assistant message dict。

        参数优先级: 显式 provider/model > tier > default。

        Args:
            messages: 消息列表，标准 OpenAI 格式
            tools: 工具定义列表（可选），标准 OpenAI 格式
            system_prompt: 系统提示词（可选）
            provider: 供应商名称（可选），不传则使用默认
            model: 模型名称（可选），不传则使用该供应商的默认模型
            tier: 模型分级 — "primary" | "utility"（可选）
                  primary: 主对话，需要最强模型
                  utility: 记忆提取/压缩/规则解析，便宜模型即可
                  不传则回退到 default
            **kwargs: 透传给底层 SDK 的额外参数

        Returns:
            统一格式的 assistant message dict
        """
        # tier 优先级: 显式 provider/model > tier > 默认
        if provider or model:
            p = self._get_provider(provider)
            resolved_model = model or self.config.default_model
        elif tier:
            provider_cfg, resolved_model = self.config.resolve_tier(tier)
            p = self._get_provider(provider_cfg.name)
        else:
            p = self._get_provider()
            resolved_model = self.config.default_model
        result = p.chat(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=resolved_model,
            **kwargs,
        )
        self._accumulate_usage(result, p.config.name, resolved_model, tier)
        return result

    def _accumulate_usage(self, result: dict, provider_name: str, model: str, tier: str | None) -> None:
        """记录单次调用的 token 消耗到累加器。

        Args:
            result: chat() 返回的 assistant message dict
            provider_name: 供应商名
            model: 模型名
            tier: 分级标签
        """
        usage = result.get("usage", {})
        if usage.get("total_tokens", 0) <= 0:
            return
        label = tier or "default"
        if label not in self._accumulator:
            self._accumulator[label] = []
        p_config = self.config.get_provider(provider_name)
        self._accumulator[label].append({
            "provider": provider_name,
            "model": model,
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            # None = 该供应商没报，不是命中 0（见 _cache_usage_fields）
            "cache_hit_tokens": usage.get("cache_hit_tokens"),
            "cache_miss_tokens": usage.get("cache_miss_tokens"),
            "cost": p_config.estimate_cost(
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
            ),
        })

    def token_summary(self) -> str:
        """返回当前会话的 token 消耗摘要，按 tier 分组。

        Returns:
            格式化的消耗统计字符串。
        """
        if not self._accumulator:
            return "（无 token 消耗数据）"

        lines = [""]
        for tier_label in sorted(self._accumulator):
            entries = self._accumulator[tier_label]
            calls = len(entries)
            prompt_total = sum(e["prompt_tokens"] for e in entries)
            completion_total = sum(e["completion_tokens"] for e in entries)
            cost_total = sum(e["cost"] for e in entries)

            models_used: dict[str, int] = {}
            for e in entries:
                key = e["model"]
                models_used[key] = models_used.get(key, 0) + 1
            model_str = ", ".join(f"{m} ({n})" for m, n in models_used.items())

            lines.append(
                f"  [{tier_label}] {model_str} — "
                f"{calls} 次调用, "
                f"输入 {prompt_total:,}t 输出 {completion_total:,}t"
                + (f", 约 ${cost_total:.4f}" if cost_total > 0 else "")
            )

        grand_prompt = sum(e["prompt_tokens"] for v in self._accumulator.values() for e in v)
        grand_completion = sum(e["completion_tokens"] for v in self._accumulator.values() for e in v)
        grand_cost = sum(e["cost"] for v in self._accumulator.values() for e in v)
        total_calls = sum(len(v) for v in self._accumulator.values())

        lines.append(
            f"  总计: {total_calls} 次调用, "
            f"输入 {grand_prompt:,}t 输出 {grand_completion:,}t"
            + (f", 约 ${grand_cost:.4f}" if grand_cost > 0 else "")
        )
        cs = self.cache_stats()
        if not cs["reported_calls"]:
            lines.append("  前缀缓存: 供应商未报告 → 命中率未知（不等于 0）")
        elif cs["hit_rate"] is None:
            lines.append("  前缀缓存: 已报告字段但全为 0 → 一次都没命中")
        else:
            lines.append(
                f"  前缀缓存: 命中 {cs['hit_tokens']:,}t / 未命中 {cs['miss_tokens']:,}t"
                f" → {cs['hit_rate']:.1%}"
                f"（{cs['reported_calls']}/{cs['calls']} 次调用有报告）"
            )
        return "\n".join(lines)

    def total_tokens(self) -> tuple[int, int]:
        """返回累计的 (prompt_tokens, completion_tokens)。

        评测按任务取差值时用：任务前后各调一次，相减得到本任务消耗。
        """
        prompt = sum(e["prompt_tokens"] for v in self._accumulator.values() for e in v)
        completion = sum(e["completion_tokens"] for v in self._accumulator.values() for e in v)
        return prompt, completion

    def reset_tokens(self) -> None:
        """清空 token 累加器（评测隔离单任务计量时，任务开始前调用）。"""
        self._accumulator.clear()

    def cache_stats(self) -> dict[str, Any]:
        """前缀缓存命中统计（按调用累加，不按 tier 分组）。

        三个结论必须能分开，否则这个数会骗人：
            reported_calls == 0   → 供应商不报缓存字段，命中率**未知**
            hit_rate == 0.0       → 报了，但一次都没命中（前缀被改烂了）
            hit_rate > 0          → 实测命中率

        `calls` 与 `reported_calls` 的差值就是「报了但从没报过」的调用数。
        """
        hit = miss = reported = 0
        calls = 0
        for entries in self._accumulator.values():
            calls += len(entries)
            for e in entries:
                h = e.get("cache_hit_tokens")
                if h is None:
                    continue
                reported += 1
                hit += h
                # ⚠️ 不能直接用 miss 字段。实测（2026-10-29，OpenAI 兼容网关 →
                # DeepSeek）：miss **恒为 0**，连第一次「什么都没缓存」的
                # 调用也报 0，而 prompt_tokens 是完整计数（= 命中 + 未命中）。
                # 直接相除会得到 hit_rate=100% 的假数字。
                # 所以 miss 优先按 prompt_tokens 反推；只有当深排查不出来
                # （Anthropic 的 prompt_tokens 不含 cache_read，可能 < hit）
                # 才退回供应商自报的值。
                m = e.get("cache_miss_tokens") or 0
                p = e.get("prompt_tokens") or 0
                if p >= h:
                    m = p - h
                miss += m
        total = hit + miss
        return {
            "calls": calls,
            "reported_calls": reported,
            "hit_tokens": hit,
            "miss_tokens": miss,
            "hit_rate": (hit / total) if total else None,
        }

    def chat_simple(
        self,
        prompt: str,
        provider: str | None = None,
        model: str | None = None,
        **kwargs: Any,
    ) -> str:
        """简单文本生成：输入字符串，返回字符串。"""
        p = self._get_provider(provider)
        resolved_model = model or self.config.default_model
        return p.chat_simple(prompt, model=resolved_model, **kwargs)


# ======================================================================
# 模块级默认客户端（懒加载）
# ======================================================================

_default_client: LLMClient | None = None


def get_client() -> LLMClient:
    """获取全局默认 LLMClient 单例。"""
    global _default_client
    if _default_client is None:
        _default_client = LLMClient()
    return _default_client

if __name__ == "__main__":
    raw = '{"text": "他说}你好", "value": 1} 尾巴'
    print(_repair_json_string(raw))
