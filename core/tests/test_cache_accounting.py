"""前缀缓存计量（core.llm_client._cache_usage_fields / cache_stats）。

## 为什么需要计量它

16 个工具的 schema 占 58 题主实验单次平均输入的 21.5%，而且是每次请求
都重发的静态前缀。但它到底花不花钱，取决于**缓存有没有命中**：

    命中 → DeepSeek 按 1/10 计费、Anthropic 按 0.1x 计费，schema 几乎免费
    不命中 → 实打实的现金成本

改之前客户端只保留 total/prompt/completion 三个字段，供应商多给的
cache 字段全被丢掉 —— 于是这个问题根本回答不了，只能靠猜。
这组测试锁住三件不能混为一谈的事：

    reported_calls == 0  供应商不报      → 命中率**未知**
    hit_rate == 0.0      报了但全未命中  → 缓存没起作用
    hit_rate > 0         实测命中率
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from core.llm_client import LLMClient, _cache_usage_fields


# ---------------------------------------------------------------------------
# 三种供应商命名
# ---------------------------------------------------------------------------

def test_deepseek_native_fields():
    raw = {"total_tokens": 100, "prompt_tokens": 90,
           "prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 30}
    assert _cache_usage_fields(raw) == {
        "cache_hit_tokens": 60, "cache_miss_tokens": 30}


def test_openai_prompt_tokens_details():
    raw = {"total_tokens": 100, "prompt_tokens": 90,
           "prompt_tokens_details": {"cached_tokens": 64}}
    assert _cache_usage_fields(raw)["cache_hit_tokens"] == 64


def test_anthropic_cache_read_input_tokens():
    raw = {"input_tokens": 20, "output_tokens": 5, "cache_read_input_tokens": 4096}
    assert _cache_usage_fields(raw)["cache_hit_tokens"] == 4096


@dataclass
class _UsageObj:
    """SDK 常给 pydantic 对象而不是 dict —— 两条路都要走得通。"""
    prompt_tokens: int = 90
    completion_tokens: int = 10
    prompt_cache_hit_tokens: int = 0
    prompt_cache_miss_tokens: int = 90


def test_works_on_attribute_style_usage():
    assert _cache_usage_fields(_UsageObj()) == {
        "cache_hit_tokens": 0, "cache_miss_tokens": 90}


def test_unreported_is_empty_not_zero():
    """供应商不报时必须返回空 dict —— 返回 0 会把「未知」伪装成「命中 0」。"""
    assert _cache_usage_fields({"prompt_tokens": 10, "completion_tokens": 1}) == {}
    assert _cache_usage_fields(None) == {}


# ---------------------------------------------------------------------------
# 累加与汇总
# ---------------------------------------------------------------------------

def _client_with(entries: list[dict]) -> LLMClient:
    c = LLMClient.__new__(LLMClient)          # 跳过 __init__，不读 config
    c._accumulator = {"default": entries}
    return c


def test_stats_when_provider_reports_nothing():
    c = _client_with([
        {"prompt_tokens": 100, "completion_tokens": 5,
         "cache_hit_tokens": None, "cache_miss_tokens": None},
    ])
    s = c.cache_stats()
    assert s["calls"] == 1
    assert s["reported_calls"] == 0
    assert s["hit_rate"] is None, "未知不能写成 0"


def test_stats_hit_rate_uses_hit_plus_miss_as_denominator():
    """分母用 hit+miss，不用 prompt_tokens —— 各供应商的口径不一样
    （Anthropic 的 input_tokens 不含 cache_read），混着除会得到假百分比。"""
    c = _client_with([
        {"prompt_tokens": 100, "completion_tokens": 5,
         "cache_hit_tokens": 80, "cache_miss_tokens": 20},
        {"prompt_tokens": 200, "completion_tokens": 5,
         "cache_hit_tokens": 120, "cache_miss_tokens": 80},
    ])
    s = c.cache_stats()
    assert s["hit_tokens"] == 200
    assert s["miss_tokens"] == 100
    assert s["hit_rate"] == pytest.approx(200 / 300)


def test_gateway_reports_zero_miss_so_derive_from_prompt_tokens():
    """实测（2026-10-29，OpenAI 兼容网关 → DeepSeek）：`prompt_cache_miss_tokens`
    **恒为 0** —— 连第一次「什么都还没缓存」的调用也报 0。

        第一次: prompt=1241 hit=0    miss=0   ← 明明是冷启动
        第二次: prompt=1241 hit=1152 miss=0

    直接用 miss 字段做分母会算出 100% 命中率 —— 一个漂亮的假数字。
    必须用 prompt_tokens 反推未命中数。
    """
    c = _client_with([
        {"prompt_tokens": 1241, "completion_tokens": 5,
         "cache_hit_tokens": 0, "cache_miss_tokens": 0},
        {"prompt_tokens": 1241, "completion_tokens": 5,
         "cache_hit_tokens": 1152, "cache_miss_tokens": 0},
    ])
    s = c.cache_stats()
    assert s["hit_tokens"] == 1152
    assert s["miss_tokens"] == 1241 + 89, "冷启动那一次必须算进未命中"
    assert s["hit_rate"] == pytest.approx(1152 / (1152 + 1330))


def test_anthropic_prompt_tokens_excludes_cache_read():
    """Anthropic 的 input_tokens 不含 cache_read，此时 prompt_tokens < hit，
    不能反推（会得到负数），只能退回自报值。"""
    c = _client_with([
        {"prompt_tokens": 20, "completion_tokens": 5,
         "cache_hit_tokens": 4096, "cache_miss_tokens": 20},
    ])
    s = c.cache_stats()
    assert s["hit_tokens"] == 4096
    assert s["miss_tokens"] == 20


def test_stats_reported_zero_is_not_unknown():
    c = _client_with([
        {"prompt_tokens": 100, "completion_tokens": 5,
         "cache_hit_tokens": 0, "cache_miss_tokens": 100},
    ])
    s = c.cache_stats()
    assert s["reported_calls"] == 1
    assert s["hit_rate"] == 0.0


def test_token_summary_says_unknown_explicitly():
    c = _client_with([{"provider": "p", "model": "m", "prompt_tokens": 10,
                       "completion_tokens": 1, "cache_hit_tokens": None,
                       "cache_miss_tokens": None, "cost": 0.0}])
    assert "未知" in c.token_summary()


def test_runner_attaches_all_four_cache_fields(monkeypatch):
    """回归锁：runner 只补 token、不补 cache → 报告里 cache_* 恒为 0。

    实测（2026-10-29，3 题实机跑）：tokens_input=106,355 而 llm_calls=0。
    0 会被读成「缓存完全没命中」，把一个「没测」变成「测出来的坏结果」。
    """
    import core.llm_client as llm_client_mod
    from evals.run_eval import _attach_usage

    c = _client_with([
        {"prompt_tokens": 1000, "completion_tokens": 10,
         "cache_hit_tokens": 800, "cache_miss_tokens": 0},
    ])
    monkeypatch.setattr(llm_client_mod, "get_client", lambda: c)

    result = _attach_usage({"outcome": "done"})
    assert result["tokens_input"] == 1000
    assert result["llm_calls"] == 1, "llm_calls 必须来自累加器的真实条数"
    assert result["cache_reported_calls"] == 1
    assert result["tokens_cache_hit"] == 800
    assert result["tokens_cache_miss"] == 200     # 反推，不是自报的 0


def test_task_summary_is_none_until_something_reports():
    from evals.metrics import TaskReport, summarize

    s = summarize([TaskReport(task_id="a", passed=True)])
    assert s["cache_hit_rate"] is None

    s = summarize([TaskReport(task_id="a", passed=True, tokens_cache_hit=70,
                              tokens_cache_miss=30, cache_reported_calls=4,
                              llm_calls=4)])
    assert s["cache_hit_rate"] == pytest.approx(0.7)
