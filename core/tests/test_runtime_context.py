"""RuntimeContext（M1）的单元测试。

锁住三件事：
  ① fork()：配置继承、运行态重置、父子隔离
  ② shared 兼容代理：转发到「当前上下文」，旧调用方不需要改
  ③ 节点持有注入的 ctx：即使全局当前上下文被切走，也只读写自己那份

全部不依赖真实 LLM / 工具执行。
"""

from __future__ import annotations

import agent.create_agent as agent_mod
from core.context import (
    RuntimeContext,
    get_context,
    new_context,
    set_context,
    shared,
)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

class FakeMemory:
    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.messages: list[dict] = []
        self.compress_arg: str | None = None
        self.context_arg: str | None = None

    def maybe_compress(self, system_prompt: str) -> None:
        self.compress_arg = system_prompt

    def build_context(self, system_prompt: str) -> list[dict]:
        self.context_arg = system_prompt
        return [{"role": "system", "content": system_prompt}]

    def add_message(self, message: dict) -> None:
        self.messages.append(message)


class FakeExecutor:
    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.tool_map: dict = {}
        self.called = False

    def parse_tool_calls(self, response):
        self.called = True
        return []

    def execute_all(self, calls):
        return []


# ---------------------------------------------------------------------------
# ① fork
# ---------------------------------------------------------------------------

def test_fork_keeps_config_and_drops_runtime_state():
    parent = RuntimeContext({
        "system_prompt": "S",
        "tools": [],
        "cwd": "/repo",
        "conv_mem": object(),
        "tool_executor": object(),
        "verify_ledger": object(),
        "metrics_collector": object(),
        "_ask_counter": {"count": 0},
        "_goal_iteration": 3,
    })

    child = parent.fork()

    assert child["system_prompt"] == "S"
    assert child["tools"] is parent["tools"]      # 配置只读共享，不复制
    for key in RuntimeContext.RUNTIME_KEYS:
        assert key not in child, f"{key} 应该被重置，不能继承"


def test_fork_is_isolated_from_parent():
    parent = RuntimeContext({"system_prompt": "S"})
    child = parent.fork()

    child["system_prompt"] = "child"
    child["extra"] = 1

    assert parent["system_prompt"] == "S"
    assert "extra" not in parent


# ---------------------------------------------------------------------------
# ② shared 兼容代理
# ---------------------------------------------------------------------------

def test_shared_proxy_follows_context_switch():
    first = new_context(system_prompt="A")
    assert shared["system_prompt"] == "A"

    second = set_context(RuntimeContext(system_prompt="B"))
    assert shared["system_prompt"] == "B"

    shared["x"] = 1
    assert second["x"] == 1
    assert "x" not in first          # 没有写回上一个上下文

    del shared["x"]
    assert "x" not in second
    assert len(shared) == len(second)
    assert dict(shared.items()) == dict(second.items())
    assert get_context() is second


def test_shared_proxy_supports_old_dict_idioms():
    set_context(RuntimeContext(a=1))

    assert shared.get("a") == 1
    assert shared.get("missing", "fallback") == "fallback"
    assert "a" in shared
    shared.update({"b": 2})
    assert shared.pop("b") == 2
    shared.clear()
    assert len(shared) == 0


# ---------------------------------------------------------------------------
# ③ 节点隔离
# ---------------------------------------------------------------------------

def test_chat_node_uses_injected_context_after_global_switch(monkeypatch):
    captured: dict = {}

    def fake_call_llm(**kwargs):
        captured.update(kwargs)
        return {"role": "assistant", "content": "ok"}

    monkeypatch.setattr("agent.runtime.chat_node.call_llm", fake_call_llm)

    mem_a, mem_b = FakeMemory("a"), FakeMemory("b")
    ctx_a = RuntimeContext({
        "conv_mem": mem_a, "system_prompt": "A", "tools": ["tool_a"],
    })
    ctx_b = RuntimeContext({
        "conv_mem": mem_b, "system_prompt": "B", "tools": ["tool_b"],
    })

    # 全局当前上下文是 B，但节点显式绑定 A
    set_context(ctx_b)
    node = agent_mod.ChatNode(ctx_a)
    action, _ = node.exec(None)

    assert action == "done"
    assert mem_a.compress_arg == "A"
    assert mem_a.context_arg == "A"
    assert [m["content"] for m in mem_a.messages] == ["ok"]
    assert mem_b.messages == []          # B 完全没被碰
    assert captured["tools"] == ["tool_a"]


def test_chat_node_without_context_falls_back_to_current(monkeypatch):
    monkeypatch.setattr(
        "agent.runtime.chat_node.call_llm",
        lambda **kwargs: {"role": "assistant", "content": "ok"},
    )
    mem = FakeMemory("legacy")
    ctx = new_context(conv_mem=mem, system_prompt="legacy", tools=[])

    node = agent_mod.ChatNode()          # 兼容旧写法
    node.exec(None)

    assert node.ctx is ctx
    assert mem.context_arg == "legacy"


def test_tool_call_node_uses_injected_context():
    executor_a = FakeExecutor("a")
    executor_b = FakeExecutor("b")
    ctx_a = RuntimeContext({
        "conv_mem": FakeMemory("a"), "tool_executor": executor_a,
    })
    ctx_b = RuntimeContext({
        "conv_mem": FakeMemory("b"), "tool_executor": executor_b,
    })

    set_context(ctx_b)
    node = agent_mod.ToolCallNode(ctx_a)
    action, _ = node.exec(None)

    assert action == "chat"
    assert executor_a.called is True
    assert executor_b.called is False
