"""ConversationMemory 自动压缩的回归测试。

锁住三件事：
  ① 带 tool_calls 的 assistant 消息**也**要提供压缩信号
     （旧实现的 `not message.get("tool_calls")` 让 ReAct 循环里永不触发）
  ② 压缩在回合开始时执行，绝不把 assistant(tool_calls) 和它的 tool 结果拆开
  ③ 摘要失败不抛异常、不每回合重试

全部不依赖真实 LLM：monkeypatch core.memory.call_llm。
"""

from __future__ import annotations

import core.memory as mem_mod
from core.memory import ConversationMemory


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _make_memory(tmp_path) -> ConversationMemory:
    return ConversationMemory(tmp_path)


def _patch_llm(monkeypatch, summary: str = "摘要内容"):
    calls = {"n": 0}

    def fake_call_llm(**_kwargs):
        calls["n"] += 1
        return {"role": "assistant", "content": summary}

    monkeypatch.setattr(mem_mod, "call_llm", fake_call_llm)
    return calls


def _patch_budget(monkeypatch, max_len: int = 1000, reserved: int = 100,
                  threshold: float = 0.9, retry_after: int = 10):
    monkeypatch.setattr(mem_mod, "MAX_CONTEXT_LENGTH", max_len)
    monkeypatch.setattr(mem_mod, "RESERVED_OUTPUT_TOKENS", reserved)
    monkeypatch.setattr(mem_mod, "COMPRESS_THRESHOLD", threshold)
    monkeypatch.setattr(mem_mod, "COMPRESS_RETRY_AFTER", retry_after)


def _tool_turn(call_id: str, content: str = "调用工具") -> dict:
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": "read", "arguments": "{}"},
        }],
    }


def _fill_tool_rounds(memory: ConversationMemory, rounds: int = 4) -> None:
    memory.add_message({"role": "user", "content": "开始任务"})
    for i in range(rounds):
        memory.add_message(_tool_turn(f"call_{i}"))
        memory.add_message({
            "role": "tool",
            "tool_call_id": f"call_{i}",
            "content": f"工具结果 {i}",
        })


def _assert_tool_chain_valid(messages: list[dict]) -> None:
    """tool 消息必须落在发起它的 assistant(tool_calls) 之后，且 id 能对上。

    一次 assistant 可以发多个 tool_calls，所以连续的 tool 消息是合法的；
    非法的是「压缩后开头突然出现一条 tool 消息」—— 它找不到发起者。
    """
    owned_ids: set[str] = set()
    for i, message in enumerate(messages):
        role = message.get("role")
        if role == "assistant":
            owned_ids = {
                tc.get("id") for tc in (message.get("tool_calls") or [])
            }
        elif role == "tool":
            assert owned_ids, f"第 {i} 条 tool 消息没有对应的 assistant(tool_calls)"
            assert message.get("tool_call_id") in owned_ids, (
                f"第 {i} 条 tool 消息的 id 不属于上一条 assistant: "
                f"{message.get('tool_call_id')} not in {owned_ids}"
            )
        else:
            owned_ids = set()


# ---------------------------------------------------------------------------
# ① 信号
# ---------------------------------------------------------------------------

def test_tool_call_message_updates_token_counter(tmp_path, monkeypatch):
    """带 tool_calls 的消息同样携带 usage，必须计入。"""
    _patch_llm(monkeypatch)
    memory = _make_memory(tmp_path)

    memory.add_message({
        "role": "assistant",
        "content": "我要读文件",
        "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "read", "arguments": "{}"}}],
        "usage": {"total_tokens": 12345},
    })

    assert memory._last_total_tokens == 12345


def test_compression_fires_on_tool_turn(tmp_path, monkeypatch):
    """核心回归：只有工具轮、没有最终回复时，压缩也要能触发。"""
    _patch_budget(monkeypatch)
    calls = _patch_llm(monkeypatch)
    memory = _make_memory(tmp_path)
    _fill_tool_rounds(memory)

    # 最后一条 assistant 带 tool_calls + usage（旧实现会在这里跳过）
    memory.add_message({
        **_tool_turn("call_last"),
        "usage": {"total_tokens": 950},   # > (1000-100)*0.9 = 810
    })

    memory.maybe_compress("system prompt")

    assert calls["n"] == 1, "工具轮没有触发压缩 —— 旧 bug 回归"
    assert memory.messages[0]["role"] == "system"
    assert "摘要内容" in memory.messages[0]["content"]


def test_no_compression_below_threshold(tmp_path, monkeypatch):
    _patch_budget(monkeypatch)
    calls = _patch_llm(monkeypatch)
    memory = _make_memory(tmp_path)
    _fill_tool_rounds(memory)

    memory.add_message({
        **_tool_turn("call_last"),
        "usage": {"total_tokens": 500},   # < 810
    })

    memory.maybe_compress("system prompt")

    assert calls["n"] == 0
    assert all(m.get("role") != "system" for m in memory.messages)


def test_estimate_drives_compression_when_usage_missing(tmp_path, monkeypatch):
    """provider 不回 usage 时，靠字符估算也要触发。"""
    _patch_budget(monkeypatch)
    calls = _patch_llm(monkeypatch)
    memory = _make_memory(tmp_path)

    memory.add_message({"role": "user", "content": "开始任务"})
    for i in range(6):
        memory.add_message(_tool_turn(f"call_{i}", "工具调用"))
        memory.add_message({
            "role": "tool",
            "tool_call_id": f"call_{i}",
            "content": "这是一段很长的工具输出。" * 80,
        })

    assert memory._last_total_tokens == 0   # 没有任何 usage
    memory.maybe_compress("system prompt")

    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# ② 边界
# ---------------------------------------------------------------------------

def test_compression_never_splits_tool_chain(tmp_path, monkeypatch):
    _patch_budget(monkeypatch)
    _patch_llm(monkeypatch)
    memory = _make_memory(tmp_path)
    _fill_tool_rounds(memory, rounds=5)
    memory.add_message({**_tool_turn("call_last"),
                        "usage": {"total_tokens": 950}})

    memory.maybe_compress("system prompt")

    assert memory.messages[0]["role"] == "system"
    _assert_tool_chain_valid(memory.messages)


def test_large_single_tool_batch_still_compresses(tmp_path, monkeypatch):
    """一整个长工具批次（>KEEP 条）也要能压缩，不能因为退让到 0 而放弃。"""
    _patch_budget(monkeypatch)
    calls = _patch_llm(monkeypatch)
    memory = _make_memory(tmp_path)

    memory.add_message({"role": "user", "content": "开始任务"})
    memory.add_message(_tool_turn("bulk"))
    for i in range(8):
        memory.add_message({
            "role": "tool",
            "tool_call_id": "bulk",
            "content": f"结果 {i}",
        })
    memory.add_message({"role": "assistant", "content": "继续"})
    memory.add_message({"role": "user", "content": "下一步"})
    memory._last_total_tokens = 950

    memory.maybe_compress("system prompt")

    assert calls["n"] == 1, "长工具批次把压缩卡死了"
    assert memory.messages[0]["role"] == "system"
    _assert_tool_chain_valid(memory.messages)


# ---------------------------------------------------------------------------
# ③ 失败处理
# ---------------------------------------------------------------------------

def test_compress_failure_does_not_raise(tmp_path, monkeypatch):
    _patch_budget(monkeypatch)

    def boom(**_kwargs):
        raise RuntimeError("utility 模型不可用")

    monkeypatch.setattr(mem_mod, "call_llm", boom)
    memory = _make_memory(tmp_path)
    _fill_tool_rounds(memory)
    memory.add_message({**_tool_turn("call_last"),
                        "usage": {"total_tokens": 950}})
    before = len(memory.messages)

    total = memory.maybe_compress("system prompt")   # 不应抛异常

    assert total >= 950
    assert len(memory.messages) == before
    assert memory._compress_failed_at == 950


def test_failed_compression_has_cooldown(tmp_path, monkeypatch):
    _patch_budget(monkeypatch, retry_after=10)
    calls = {"n": 0}

    def boom(**_kwargs):
        calls["n"] += 1
        raise RuntimeError("down")

    monkeypatch.setattr(mem_mod, "call_llm", boom)
    memory = _make_memory(tmp_path)
    _fill_tool_rounds(memory)
    memory.add_message({**_tool_turn("call_last"),
                        "usage": {"total_tokens": 950}})

    memory.maybe_compress("system prompt")
    memory.maybe_compress("system prompt")   # 没涨，不该重试
    assert calls["n"] == 1

    memory._last_total_tokens = 970          # 涨过 failed_at + 10
    memory.maybe_compress("system prompt")
    assert calls["n"] == 2
