"""LLM 客户端（core/llm_client.py）的容错单元测试。

聚焦：
  - 错误分类（_should_retry：可重试 vs 不可重试）
  - 供应商级 vs 模型级（_is_provider_error）
  - 指数退避 + 抖动（_jitter）
  - 模型降级链构建（_build_fallback_models）
  - 单模型重试循环（_call_with_retry）
全部不发起真实 API 请求。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.llm_client import BaseProvider


class _DummyProvider(BaseProvider):
    """最小可实例化的 provider，仅用于测试容错逻辑，不真正发请求。"""

    def chat(self, messages, tools=None, system_prompt=None, model=None, **kwargs):
        return {"role": "assistant", "content": ""}


def make_provider(models=None, max_retries=2, retry_wait=0.01):
    """构造一个带可控配置的 provider 实例。"""
    config = SimpleNamespace(
        models=models or [],
        extra={"max_retries": max_retries, "retry_wait": retry_wait},
    )
    return _DummyProvider(config)


def _openai_exc(cls, status_code=None):
    """构造一个 openai SDK 异常实例（各异常类构造参数不同）。"""
    from openai import APITimeoutError, APIConnectionError

    if cls is APITimeoutError:
        return APITimeoutError("request timed out")
    if cls is APIConnectionError:
        return APIConnectionError(request=MagicMock())
    resp = MagicMock()
    resp.status_code = status_code
    return cls("msg", response=resp, body={})


def test_thinking_disabled_env_flag(monkeypatch):
    from core.llm_client import _thinking_disabled

    monkeypatch.delenv("OPENCLAW_DISABLE_THINKING", raising=False)
    assert _thinking_disabled() is False

    for value in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv("OPENCLAW_DISABLE_THINKING", value)
        assert _thinking_disabled() is True

    monkeypatch.setenv("OPENCLAW_DISABLE_THINKING", "0")
    assert _thinking_disabled() is False


# ---------------------------------------------------------------------------
# 模型锁定（对比评测用）
# ---------------------------------------------------------------------------

def _raw_config() -> dict:
    return {
        "llm": {
            "default": {"provider": "p", "model": "main"},
            "tiers": {"primary": {"provider": "p", "model": "main"}},
            "providers": {
                "p": {"kind": "openai-compatible", "models": ["main", "alt"]},
            },
        },
    }


def test_dedicated_key_does_not_pick_up_another_providers_legacy_key(monkeypatch):
    from core.llm_config import LLMConfig

    raw = _raw_config()
    raw["llm"]["providers"]["p"].update(api_key_env="OPENAI_OFFICIAL_API_KEY", allow_legacy_api_key=False)
    monkeypatch.setenv("OPENAI_API_KEY", "legacy-test-key")
    monkeypatch.delenv("OPENAI_OFFICIAL_API_KEY", raising=False)
    assert not LLMConfig._parse(raw).get_provider().api_key
    monkeypatch.setenv("OPENAI_OFFICIAL_API_KEY", "official-test-key")
    assert LLMConfig._parse(raw).get_provider().api_key == "official-test-key"


@pytest.mark.parametrize("disable_thinking", ["0", "1"])
def test_gpt6_sol_chat_tools_use_supported_reasoning_effort(monkeypatch, disable_thinking):
    import openai
    from core.llm_config import ProviderConfig
    from core.llm_client import OpenAICompatProvider

    create = MagicMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=[]))], usage=None))
    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    monkeypatch.setenv("OPENCLAW_DISABLE_THINKING", disable_thinking)
    provider = OpenAICompatProvider(ProviderConfig("openai", "openai-compatible", "https://api.openai.com/v1",
                                                   "test-key", ["gpt-6-sol"]))
    tools = [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}]
    provider.chat([{"role": "user", "content": "Read the file"}], tools=tools)
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == "gpt-6-sol" and kwargs["reasoning_effort"] == "none"
    assert kwargs["tools"] == tools and "extra_body" not in kwargs


def test_env_model_override_locks_default_and_primary(monkeypatch):
    from core.llm_config import LLMConfig

    monkeypatch.setenv("OPENCLAW_LLM_MODEL", "alt")
    cfg = LLMConfig._apply_env_overrides(LLMConfig._parse(_raw_config()))

    assert cfg.default_model == "alt"
    assert cfg.resolve_tier("primary")[1] == "alt"


def test_responses_replays_reasoning_and_local_tool_results(tmp_path, monkeypatch):
    import json
    import httpx
    import openai
    from agent.create_agent import _build_agent
    from core.llm_client import LLMClient
    from core.llm_config import LLMConfig

    raw = _raw_config()
    raw["llm"]["default"]["model"] = "gpt-6.2-sol"
    raw["llm"]["providers"]["p"].update(kind="openai-responses", base_url="https://api.openai.com/v1",
                                       models=["gpt-6.2-sol"], api_key="offline-key", reasoning_effort="low")
    cfg = LLMConfig._parse(raw)
    llm = LLMClient(cfg)
    monkeypatch.chdir(tmp_path)
    runtime = _build_agent(tmp_path, tmp_path)
    (tmp_path / "example.py").write_text("answer = 42\n", encoding="utf-8")
    memory = runtime.conv_mem
    memory.add_message({"role": "user", "content": "Read example.py"})
    output = [
        {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"},
        {"type": "message", "id": "msg_1", "role": "assistant", "phase": "commentary", "status": "completed",
         "content": [{"type": "output_text", "text": "Reading file.", "annotations": []}]},
        {"type": "function_call", "id": "fc_1", "call_id": "call_read", "name": "read",
         "arguments": '{"path":"example.py"}'},
    ]
    requests = []

    def endpoint(request):
        assert str(request.url) == "https://api.openai.com/v1/responses"
        body = json.loads(request.content)
        assert body["model"] == "gpt-6.2-sol" and body["store"] is False and body["reasoning"] == {"effort": "low"}
        assert body["tools"][0]["name"] == "read" and body["tools"][0]["strict"] is False
        requests.append(body)
        items = output if len(requests) == 1 else [
            {"type": "message", "id": "msg_2", "role": "assistant", "phase": "final_answer", "status": "completed",
             "content": [{"type": "output_text", "text": "42", "annotations": []}]}]
        return httpx.Response(200, json={"id": "resp_test", "object": "response", "status": "completed",
                              "output": items, "usage": {"total_tokens": 25, "input_tokens": 20, "output_tokens": 5,
                              "input_tokens_details": {"cached_tokens": 8}, "output_tokens_details": {"reasoning_tokens": 2}}})

    sdk = openai.OpenAI
    with httpx.Client(transport=httpx.MockTransport(endpoint)) as http:
        monkeypatch.setattr(openai, "OpenAI", lambda **kw: sdk(http_client=http, **kw))
        tools = [runtime.executor.tool_map["read"].to_llm_format()]
        first = llm.chat(memory.build_context(), tools=tools)
        memory.add_message(first)
        calls = runtime.executor.parse_tool_calls(first)
        result = runtime.executor.execute(calls[0])
        assert not result.is_error and "answer = 42" in result.content
        memory.add_message({"role": "tool", "tool_call_id": result.tool_call_id, "content": result.content})
        final = llm.chat(memory.build_context(), tools=tools)
    assert final["content"] == "42" and first["usage"]["cache_hit_tokens"] == 8
    assert requests[1]["input"][-4:-1] == output
    assert requests[1]["input"][-1] == {"type": "function_call_output", "call_id": "call_read", "output": result.content}


def test_intent_schema_on_responses_wire(monkeypatch):
    import httpx
    import json
    import openai
    from core.llm_client import LLMClient
    from core.llm_config import LLMConfig
    from evals.intent_model import MeteredClient
    from intent.interpretation import interpret
    from intent.interpretation_schema import FORMAT

    raw = _raw_config()
    raw["llm"]["providers"]["p"].update(kind="openai-responses", api_key="offline-key",
                                       base_url="https://mock.invalid/v1", models=["main"], max_retries=0)
    llm = MeteredClient(LLMClient(LLMConfig._parse(raw)))
    text = "这个字段区分大小写。"
    reading = {"expression": {"value": "statement", "quote": text, "turn": 0},
               "deliveries": [], "actions": [], "constraints": [], "unresolved": []}

    def endpoint(request):
        body = json.loads(request.content)
        assert request.url.path.endswith("/responses")
        assert body["text"]["format"] == FORMAT
        assert "tools" not in body
        return httpx.Response(200, json={"id": "resp_test", "object": "response", "status": "completed",
                              "output": [{"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
                                          "content": [{"type": "output_text", "text": json.dumps(reading),
                                                       "annotations": []}]}]})

    sdk = openai.OpenAI
    with httpx.Client(transport=httpx.MockTransport(endpoint)) as http:
        monkeypatch.setattr(openai, "OpenAI", lambda **kw: sdk(http_client=http, **kw))
        assert interpret(text, client=llm).source == "model"
    assert llm.calls == 1


def test_no_env_keeps_configured_model(monkeypatch):
    from core.llm_config import LLMConfig

    monkeypatch.delenv("OPENCLAW_LLM_MODEL", raising=False)
    cfg = LLMConfig._apply_env_overrides(LLMConfig._parse(_raw_config()))

    assert cfg.default_model == "main"
    assert cfg.resolve_tier("primary")[1] == "main"


# ---------------------------------------------------------------------------
# 请求超时
# ---------------------------------------------------------------------------

def test_request_timeout_default_and_override():
    """默认 300s；供应商配置里可覆盖。

    这个值必须存在：SDK 默认 600s 且自带 2 次重试，一次卡死的请求会
    静默耗掉半小时，评测里等价于「整个 run 挂住」。
    """
    assert make_provider()._request_timeout() == 300.0

    config = SimpleNamespace(models=[], extra={"timeout": 45})
    assert _DummyProvider(config)._request_timeout() == 45.0

    config = SimpleNamespace(models=[], extra={"timeout": 0})
    assert _DummyProvider(config)._request_timeout() == 1.0     # 不合法值兜底


# ---------------------------------------------------------------------------
# 指数退避 _jitter
# ---------------------------------------------------------------------------

def test_jitter_bounds():
    # base=1.0：attempt=0 → [0.5,1.5]，attempt=1 → [1.0,3.0]，attempt=2 → [2.0,6.0]
    for _ in range(100):
        assert 0.5 <= BaseProvider._jitter(1.0, 0) <= 1.5
        assert 1.0 <= BaseProvider._jitter(1.0, 1) <= 3.0
        assert 2.0 <= BaseProvider._jitter(1.0, 2) <= 6.0


def test_jitter_cap():
    # 退避上限 cap 默认 60s
    for _ in range(50):
        assert BaseProvider._jitter(10.0, 10) <= 60.0


# ---------------------------------------------------------------------------
# 降级链构建 _build_fallback_models
# ---------------------------------------------------------------------------

def test_fallback_empty_models():
    p = make_provider(models=[])
    assert p._build_fallback_models("m1") == ["m1"]


def test_fallback_resolved_first():
    # 当前模型排最前，其余按 config.models 原序去重
    p = make_provider(models=["A", "B", "C"])
    assert p._build_fallback_models("B") == ["B", "A", "C"]


def test_fallback_resolved_not_in_list():
    p = make_provider(models=["A", "B"])
    assert p._build_fallback_models("X") == ["X", "A", "B"]


def test_fallback_dedup():
    p = make_provider(models=["A", "A", "B", "C"])
    assert p._build_fallback_models("B") == ["B", "A", "C"]


def test_fallback_disabled_by_env(monkeypatch):
    """评测必须一题一个模型：开关打开时降级链只剩起始模型。

    否则一次 429 之后同一批结果里混着不同模型，而报告只记起始模型。
    """
    p = make_provider(models=["A", "B", "C"])

    monkeypatch.setenv("OPENCLAW_NO_MODEL_FALLBACK", "1")
    assert p._build_fallback_models("B") == ["B"]

    monkeypatch.setenv("OPENCLAW_NO_MODEL_FALLBACK", "0")
    assert p._build_fallback_models("B") == ["B", "A", "C"]


# ---------------------------------------------------------------------------
# 错误分类 _should_retry
# ---------------------------------------------------------------------------

def test_should_retry_generic():
    p = make_provider()
    assert p._should_retry(TimeoutError("x")) is True
    assert p._should_retry(ConnectionError("x")) is True
    assert p._should_retry(ValueError("x")) is False


def test_should_retry_openai():
    pytest.importorskip("openai")
    from openai import (
        APITimeoutError,
        APIConnectionError,
        InternalServerError,
        RateLimitError,
        AuthenticationError,
        BadRequestError,
    )

    p = make_provider()
    assert p._should_retry(_openai_exc(APITimeoutError)) is True
    assert p._should_retry(_openai_exc(APIConnectionError)) is True
    assert p._should_retry(_openai_exc(InternalServerError, 500)) is True
    assert p._should_retry(_openai_exc(RateLimitError, 429)) is True
    assert p._should_retry(_openai_exc(AuthenticationError, 401)) is False
    assert p._should_retry(_openai_exc(BadRequestError, 400)) is False


# ---------------------------------------------------------------------------
# 供应商级 vs 模型级 _is_provider_error
# ---------------------------------------------------------------------------

def test_is_provider_error_auth():
    pytest.importorskip("openai")
    from openai import AuthenticationError

    p = make_provider()
    assert p._is_provider_error(_openai_exc(AuthenticationError, 401)) is True


def test_is_provider_error_network():
    # 网络/超时问题 → 不是供应商级错误（换模型也未必有用，但这里归类为模型级）
    p = make_provider()
    assert p._is_provider_error(ConnectionError("x")) is False
    assert p._is_provider_error(TimeoutError("x")) is False


# ---------------------------------------------------------------------------
# 单模型重试 _call_with_retry
# ---------------------------------------------------------------------------

def test_call_with_retry_success():
    p = make_provider()
    assert p._call_with_retry(lambda: "ok") == "ok"


def test_call_with_retry_no_retry_on_deterministic():
    p = make_provider()
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        raise ValueError("bad request")

    with pytest.raises(ValueError):
        p._call_with_retry(fn)
    assert calls["n"] == 1  # 不可重试 → 不重试


def test_call_with_retry_retry_then_success():
    p = make_provider(max_retries=3, retry_wait=0.01)
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if calls["n"] < 3:
            raise TimeoutError("flaky")
        return "ok"

    assert p._call_with_retry(fn) == "ok"
    assert calls["n"] == 3


def test_call_with_retry_exhausted():
    p = make_provider(max_retries=2, retry_wait=0.01)
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        raise TimeoutError("always fail")

    with pytest.raises(TimeoutError):
        p._call_with_retry(fn)
    assert calls["n"] == 3  # max_retries=2 → 尝试 3 次
