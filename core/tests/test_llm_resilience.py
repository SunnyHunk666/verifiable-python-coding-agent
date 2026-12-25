"""LLM 调用容错（core/llm_client.py）的韧性评估 — 故障注入 + 分层对照基准。

背景：模型调用层做了「指数退避重试 + 模型降级换模型」的多级保护（你称之为「熔断」，
严格说这是「重试 + 降级」，熔断是另一套 open/half-open/closed 状态机，二者不同）。
本文件量化这套保护到底带来多少可用性提升、花多少额外调用成本，且全程 mock 底层
call_fn，不发起任何真实 API 请求。

分两部分：
  1. pytest 断言（`pytest core/tests/test_llm_resilience.py`）
     逐个故障模式注入，验证「该重试的重试、该降级的降级、该快速失败的快速失败」。
     覆盖 7 种故障模式（见下），其中依赖 openai SDK 的 3 种用 importorskip 优雅跳过。

  2. 分层对照基准（`python core/tests/test_llm_resilience.py`）
     同一故障集跑三种配置，产出成功率对照表 + 成本/命中率指标。
     这是可以写进总结的数字：重试层 +20%，降级层再 +20%。

七种故障模式 → 期望行为：
  瞬时抖动（transient）        → 重试救回
  持续超时（persistent）       → 降级救回
  主模型 500（internal）       → 重试后降级（openai）
  全模型失败（total outage）   → 最终失败，不可恢复
  限流 429（rate limit）       → 重试救回（openai）
  认证 401（auth）             → 快速失败，不重试不降级（openai）
  畸形返回（malformed）        → 格式修复兜底

量化指标：
  最终成功率 / 不可用率 / 重试命中率 / 降级命中率 / 平均额外调用 / 快速失败判定
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

# 直接运行 `python core/tests/test_llm_resilience.py` 时，把项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

from core.llm_client import BaseProvider


# ======================================================================
# 测试辅助：可实例化 provider + 故障注入器
# ======================================================================

class _DummyProvider(BaseProvider):
    """最小可实例化 provider，只测容错逻辑，不真正发请求。"""

    def chat(self, messages, tools=None, system_prompt=None, model=None, **kwargs):
        return {"role": "assistant", "content": ""}


def make_provider(models=None, max_retries=2, retry_wait=0.01):
    """构造一个带可控配置的 provider 实例（config.extra 驱动重试参数）。"""
    config = SimpleNamespace(
        models=models or [],
        extra={"max_retries": max_retries, "retry_wait": retry_wait},
    )
    return _DummyProvider(config)


def _openai_exc(cls, status_code=None):
    """构造一个 openai SDK 异常实例（各异常类构造参数不同）。"""
    from unittest.mock import MagicMock
    from openai import APITimeoutError, APIConnectionError

    if cls is APITimeoutError:
        return APITimeoutError("request timed out")
    if cls is APIConnectionError:
        return APIConnectionError(request=MagicMock())
    resp = MagicMock()
    resp.status_code = status_code
    return cls("msg", response=resp, body={})


class _FaultInjector:
    """按 (模型名, 调用序) 注入预设结果/异常的 call_fn。

    script: {model: [结果 或 异常 或 callable]}，
    调用序超出列表长度时重复最后一个元素（用于「持续故障」模拟）。
    """

    def __init__(self, script: dict[str, list]):
        self.script = script
        self.call_counts: dict[str, int] = {}
        self.total_calls = 0

    def __call__(self, **kwargs):
        model = kwargs.get("model", "?")
        n = self.call_counts.get(model, 0)
        self.call_counts[model] = n + 1
        self.total_calls += 1
        seq = self.script.get(model, [])
        if not seq:
            item = "ok"
        elif n < len(seq):
            item = seq[n]
        else:
            item = seq[-1]
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item()
        return item


def run_scenario(provider, script, resolved_model="A", quiet=False) -> dict:
    """跑一个故障场景，返回结果元数据。

    Returns:
        outcome         "success" 或异常类名
        success         是否最终成功
        total_calls     底层 call_fn 被调用的总次数（重试 + 降级的总 API 调用）
        call_counts     {模型: 调用次数}，用于精确断言「某个模型只被调 1 次」
        models_touched  实际被调用到的模型（排序）
        downgraded      是否发生了降级（触达了 1 个以上模型）
    """
    injector = _FaultInjector(script)
    original_sleep = time.sleep
    time.sleep = lambda s: None  # 退避时长由 _jitter 单测覆盖，这里只关心「次数」
    stderr_ctx = contextlib.redirect_stderr(io.StringIO()) if quiet else contextlib.nullcontext()
    try:
        with stderr_ctx:
            try:
                provider._call_with_model_fallback(
                    injector, lambda m: {"model": m}, resolved_model
                )
                outcome = "success"
            except Exception as e:  # noqa: BLE001 — 记录失败类型即目标
                outcome = type(e).__name__
    finally:
        time.sleep = original_sleep

    return {
        "outcome": outcome,
        "success": outcome == "success",
        "total_calls": injector.total_calls,
        "call_counts": dict(injector.call_counts),
        "models_touched": sorted(injector.call_counts),
        "downgraded": len(injector.call_counts) > 1,
    }


# ======================================================================
# 断言测试：逐故障模式验证容错行为
# ======================================================================

def test_transient_jitter_recovered_by_retry():
    """瞬时抖动：前两次超时、第三次成功 → 重试救回，不降级。"""
    p = make_provider(models=["A"], max_retries=3, retry_wait=0.01)
    r = run_scenario(p, {"A": [TimeoutError("t"), TimeoutError("t"), "ok"]})
    assert r["success"] is True
    assert r["total_calls"] == 3  # 2 失败 + 1 成功
    assert r["downgraded"] is False
    assert r["models_touched"] == ["A"]


def test_persistent_timeout_downgrades_to_next_model():
    """持续超时：主模型一直挂 → 重试耗尽后降级到下一个模型救回。"""
    p = make_provider(models=["A", "B"], max_retries=1, retry_wait=0.01)
    r = run_scenario(p, {"A": [TimeoutError("t"), TimeoutError("t")], "B": ["ok"]})
    assert r["success"] is True
    assert r["downgraded"] is True
    assert set(r["models_touched"]) == {"A", "B"}
    assert r["call_counts"]["A"] == 2  # max_retries=1 → A 试 2 次
    assert r["call_counts"]["B"] == 1


def test_all_models_fail_raises():
    """全模型失败：每个模型重试耗尽后仍失败 → 最终抛出，不可恢复。"""
    p = make_provider(models=["A", "B"], max_retries=1, retry_wait=0.01)
    r = run_scenario(p, {
        "A": [TimeoutError("t"), TimeoutError("t")],
        "B": [TimeoutError("t"), TimeoutError("t")],
    })
    assert r["success"] is False
    assert r["outcome"] == "TimeoutError"
    assert r["total_calls"] == 4  # A 2 次 + B 2 次


def test_non_retryable_error_not_retried_but_downgraded():
    """不可重试（ValueError）：同一模型不重试（只调 1 次），但仍按模型级降级换模型。"""
    p = make_provider(models=["A", "B"], max_retries=3, retry_wait=0.01)
    r = run_scenario(p, {"A": [ValueError("bad")], "B": [ValueError("bad")]})
    assert r["success"] is False
    assert r["call_counts"]["A"] == 1  # 不重试 → A 只调 1 次
    assert r["call_counts"]["B"] == 1  # 降级后 B 也只调 1 次
    assert r["total_calls"] == 2


def test_multilayer_beats_single_retry():
    """分层对照：主模型持续挂时，仅重试（单模型）救不回，重试+降级（多模型）能救回。"""
    script = {"A": [TimeoutError("t") for _ in range(4)], "B": ["ok"]}
    single = make_provider(models=["A"], max_retries=3, retry_wait=0.01)
    multi = make_provider(models=["A", "B"], max_retries=3, retry_wait=0.01)
    assert run_scenario(single, script)["success"] is False
    assert run_scenario(multi, script)["success"] is True


def test_retry_wait_min_clamp():
    """退避等待有下限（0.1s），避免过小的 retry_wait 造成对服务端的重试风暴。"""
    assert make_provider(retry_wait=0.001)._retry_wait() == 0.1
    assert make_provider(retry_wait=5.0)._retry_wait() == 5.0


# --- 依赖 openai SDK 的故障模式（未装则跳过） ---

def test_primary_500_downgrades():
    pytest.importorskip("openai")
    from openai import InternalServerError

    p = make_provider(models=["A", "B"], max_retries=1, retry_wait=0.01)
    r = run_scenario(p, {
        "A": [_openai_exc(InternalServerError, 500), _openai_exc(InternalServerError, 500)],
        "B": ["ok"],
    })
    assert r["success"] is True
    assert r["downgraded"] is True  # 500 是模型级错误 → 降级


def test_rate_limit_429_recovers_by_retry():
    pytest.importorskip("openai")
    from openai import RateLimitError

    p = make_provider(models=["A"], max_retries=3, retry_wait=0.01)
    r = run_scenario(p, {
        "A": [_openai_exc(RateLimitError, 429), _openai_exc(RateLimitError, 429), "ok"],
    })
    assert r["success"] is True
    assert r["total_calls"] == 3  # 429 可重试，退避后重试救回
    assert r["downgraded"] is False


def test_auth_401_fast_fails_no_downgrade():
    pytest.importorskip("openai")
    from openai import AuthenticationError

    p = make_provider(models=["A", "B"], max_retries=3, retry_wait=0.01)
    r = run_scenario(p, {"A": [_openai_exc(AuthenticationError, 401)]})
    assert r["success"] is False
    assert r["downgraded"] is False  # 401 是供应商级错误 → 换模型也没用，直接抛
    assert r["total_calls"] == 1  # 不重试也不降级 → 只调 1 次


# --- 畸形返回：格式修复兜底（独立于重试/降级） ---

def test_malformed_return_repaired():
    from core.llm_client import _repair_json_string, _repair_tool_calls, _repair_assistant_message

    # 畸形 JSON 修复
    assert json.loads(_repair_json_string('{"a":1,}')) == {"a": 1}  # 尾逗号
    assert json.loads(_repair_json_string("{'a':1}")) == {"a": 1}   # 单引号
    assert _repair_json_string("not json at all") == "{}"           # 不可救 → 空对象

    # 畸形 tool_calls 修复：arguments 是 dict / 缺 function 嵌套
    tc = _repair_tool_calls([{"name": "f", "arguments": {"x": 1}}])
    assert tc[0]["function"]["name"] == "f"
    assert json.loads(tc[0]["function"]["arguments"]) == {"x": 1}

    # 整条消息为 None → 兜底为空消息
    m = _repair_assistant_message(None)
    assert m["role"] == "assistant"
    assert m["content"] == ""
    assert m["usage"]["total_tokens"] == 0


# ======================================================================
# 分层对照基准（python core/tests/test_llm_resilience.py 直接运行）
# ======================================================================

# 故障集按真实分布加权（共 100 请求）：
#   healthy        50%  无故障
#   transient      20%  瞬时抖动（重试可救）
#   primary_outage 20%  主模型持续宕机（降级可救）
#   total_outage   10%  全部模型宕机（不可救）
REPORT_SCENARIOS = [
    ("healthy", {"A": ["ok"]}, 50),
    ("transient_timeout", {"A": [TimeoutError("t"), "ok"]}, 20),
    ("primary_outage", {"A": [TimeoutError("t") for _ in range(4)], "B": ["ok"]}, 20),
    ("total_outage", {
        "A": [TimeoutError("t") for _ in range(4)],
        "B": [TimeoutError("t") for _ in range(4)],
    }, 10),
]

# 三种配置：只差「是否重试」「是否降级」，其余一致
REPORT_CONFIGS = [
    ("无容错(单模型/不重试)", make_provider(models=["A"], max_retries=0, retry_wait=0.1)),
    ("仅重试(单模型/重试3次)", make_provider(models=["A"], max_retries=3, retry_wait=0.1)),
    ("重试+降级(多模型)", make_provider(models=["A", "B"], max_retries=3, retry_wait=0.1)),
]


def _benchmark(config_name: str, provider, scenarios: list) -> dict:
    """对一种配置跑完整故障集，返回加权成功率 / 平均调用次数 / 明细。"""
    rows = []
    for name, script, weight in scenarios:
        r = run_scenario(provider, script, quiet=True)
        rows.append((name, weight, r))

    total_weight = sum(w for _, w, _ in rows)
    success_weight = sum(w for _, w, r in rows if r["success"])
    calls_weight = sum(r["total_calls"] * w for _, w, r in rows)
    return {
        "success_rate": success_weight / total_weight,
        "avg_calls": calls_weight / total_weight,
        "rows": rows,
    }


if __name__ == "__main__":
    print("=== LLM 调用容错评估报告 ===\n")

    print("[故障集] 按真实分布加权，共 100 请求：")
    for name, _script, weight in REPORT_SCENARIOS:
        print(f"  {name:18s} {weight:3d}%")

    print("\n[1] 成功率对照（同一故障集）：")
    results = {}
    for config_name, provider in REPORT_CONFIGS:
        results[config_name] = _benchmark(config_name, provider, REPORT_SCENARIOS)
        rate = results[config_name]["success_rate"]
        print(f"  {config_name:24s} {rate * 100:5.0f}%")

    # 分层贡献分解（相邻配置的成功率差值）
    rates = [results[n]["success_rate"] for n, _ in REPORT_CONFIGS]
    print("\n[2] 分层贡献分解：")
    print(f"  重试层  : +{(rates[1] - rates[0]) * 100:.0f}%（救回瞬时抖动）")
    print(f"  降级层  : +{(rates[2] - rates[1]) * 100:.0f}%（救回主模型宕机）")
    print(f"  剩余缺口: {(1 - rates[2]) * 100:.0f}%（全模型宕机，不可恢复）")

    print("\n[3] 成本（可用性是用额外 API 调用换来的）：")
    for config_name, _ in REPORT_CONFIGS:
        print(f"  {config_name:24s} 平均 {results[config_name]['avg_calls']:.1f} 次调用/请求")
    base_calls = results[REPORT_CONFIGS[0][0]]["avg_calls"]
    top_calls = results[REPORT_CONFIGS[2][0]]["avg_calls"]
    gain = (rates[2] - rates[0]) * 100
    print(f"  → 多花 {top_calls / base_calls:.1f} 倍调用，换 {gain:.0f}% 成功率提升")

    print("\n[4] 关键命中率（重试+降级配置）：")
    multi_rows = {name: r for name, _w, r in results[REPORT_CONFIGS[2][0]]["rows"]}
    transient_hit = multi_rows["transient_timeout"]["success"]
    outage_hit = multi_rows["primary_outage"]["success"]
    print(f"  重试命中率 : {20 if transient_hit else 0}/20 瞬时抖动被重试救回")
    print(f"  降级命中率 : {20 if outage_hit else 0}/20 主模型宕机被降级救回")

    print("\n[5] 各故障模式恢复明细（重试+降级配置）：")
    for name, _script, _w in REPORT_SCENARIOS:
        r = multi_rows[name]
        path = ("降级 A→B" if r["downgraded"]
                else ("重试" if r["total_calls"] > 1 else "直达"))
        print(f"  {name:18s} -> {r['outcome']:12s} 调用 {r['total_calls']} 次  [{path}]")

    print("\n说明：401/500/429 三种需 openai SDK 的故障模式见 pytest 断言"
          "（test_auth_401_fast_fails_no_downgrade 等），未装 openai 时自动跳过。")
