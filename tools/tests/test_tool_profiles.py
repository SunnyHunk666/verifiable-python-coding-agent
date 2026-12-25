"""工具档位（tools/profiles.py）与它的装配点。

## 这组测试在防什么

「精简工具」这个动作有两个容易犯的错，而且都不会报错：

  ① **摘错**：把还在用的工具摘掉，分数掉了，但报告里只看到「这轮变差了」，
     没人知道是工具集变了。所以 lean 的成员是被 160 条轨迹的调用次数
     锁死的 —— 这里逐条钉住，改动必须是有意识的。
  ② **只摘一半**：ctx["tools"] 摘了、executor 没摘（或反过来）。
     前者让模型以为工具不存在，后者让工具「隐藏但仍可调用」——
     调了能成功，于是统计里看不出来，但它不该存在。
     这正是 run_tests 当年踩过的坑的反面（只注册进 executor）。

另外锁住「默认 full」：加档位这件事本身不能悄悄改变基线。
"""

from __future__ import annotations

import pytest

from tools.profiles import (
    ENV_VAR,
    PROFILES,
    PROTECTED,
    apply_profile,
    dropped_names,
    profile_name,
    schema_chars,
)

# 58 题主实验的单次平均输入（2026-10-29 实测，见 WORKLOG）
AVG_INPUT_TOKENS_PER_CALL = 13610


def _all_tools(tmp_path):
    """组装与 _build_agent 相同的 16 个工具（不含 ctx，纯装配）。"""
    from pathlib import Path

    from memory.utils import _make_memory_tools
    from tools import get_tools
    from tools.ask_user import make_ask_user_tool
    from tools.git_tools import make_git_commit_tool
    from tools.verification.run_tests import VerifyLedger, make_run_tests_tool

    from agent.create_agent import GoalState, make_goal_complete_tool

    root = Path(tmp_path)
    ledger = VerifyLedger()
    return (
        list(get_tools())
        + [
            make_goal_complete_tool(GoalState(), root, ledger),
            make_git_commit_tool(root),
            make_run_tests_tool(root, ledger),
            make_ask_user_tool(),
        ]
        + list(_make_memory_tools())
    )


# ---------------------------------------------------------------------------
# 档位定义
# ---------------------------------------------------------------------------

def test_full_is_the_default_and_a_no_op(monkeypatch):
    """默认档位必须是 full —— 加档位不能改变任何现有行为。"""
    monkeypatch.delenv(ENV_VAR, raising=False)
    assert profile_name() == "full"
    assert dropped_names() == frozenset()


def test_unknown_profile_falls_back_to_full(monkeypatch):
    """写错名字时宁可用全量，也不能用空工具集跑一整个评测。"""
    monkeypatch.setenv(ENV_VAR, "typo-profile")
    assert profile_name() == "full"


def test_goal_complete_can_never_be_dropped(monkeypatch):
    """出口工具一旦被摘，agent 就没有合法收工方式（见终止分类那轮工作）。"""
    for name, drops in PROFILES.items():
        assert not (drops & PROTECTED), f"档位 {name} 摘掉了受保护工具"


def test_lean_drops_exactly_the_measured_dead_tools():
    """lean 的成员由 160 条轨迹的调用次数决定，不是凭感觉挑的。

        memory_*      write/search/list 均 0 次调用，read 仅 2 次；
                      评测会话即焚，写了没人读
        search        评测默认断网（tools/execution/offline.py）—— 注意这个理由在
                      2026-10-30 之前是假的：当时没人断网，模型真的用它抄答案
        git_commit    0 次调用，且与 goal_complete 收工时的自动提交重复
    """
    assert PROFILES["lean"] == frozenset({
        "memory_read", "memory_write", "memory_search", "memory_list",
        "search", "git_commit",
    })


def test_lean_keeps_the_high_frequency_tools():
    """ls/find/grep 调用次数高（153/25/29 次）且 schema 便宜，不能因为
    「bash 也能干」就摘掉 —— 那是用失败重试换 token。"""
    assert not (PROFILES["lean"] & {"ls", "find", "grep", "bash", "read", "write", "edit"})
    # run_tests 0 次调用是 bug 不是无用：它是验证闸门唯一的结构化通道
    assert "run_tests" not in PROFILES["lean"]
    # ask_user 的 5 次调用全在 intent 赛道
    assert "ask_user" not in PROFILES["lean"]


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------

def test_apply_profile_preserves_order(tmp_path):
    """schema 的字节序也是 prompt 前缀的一部分，重排会让缓存前缀失效。"""
    tools = _all_tools(tmp_path)
    kept, _ = apply_profile(tools, "lean")
    names = [t.name for t in tools if t.name in {k.name for k in kept}]
    assert [t.name for t in kept] == names


def test_apply_profile_returns_both_sides(tmp_path):
    tools = _all_tools(tmp_path)
    kept, removed = apply_profile(tools, "lean")
    assert len(kept) + len(removed) == len(tools)
    assert {t.name for t in removed} == dropped_names("lean")


def test_lean_actually_saves_a_measurable_share(tmp_path):
    """省不到 5% 就没有做它的理由 —— 这条是「值不值得」回归锁。"""
    tools = _all_tools(tmp_path)
    full_chars = schema_chars(tools)
    lean_chars = schema_chars(apply_profile(tools, "lean")[0])
    saved_tokens = (full_chars - lean_chars) / 3          # 中文/代码混排 ≈ 3 字符/token
    assert saved_tokens / AVG_INPUT_TOKENS_PER_CALL >= 0.05


def test_full_profile_is_a_no_op_on_the_real_tool_set(tmp_path):
    tools = _all_tools(tmp_path)
    kept, removed = apply_profile(tools, "full")
    assert removed == []
    assert kept == tools


# ---------------------------------------------------------------------------
# 与 _build_agent 的接线（最容易只摘一半的地方）
# ---------------------------------------------------------------------------

def test_build_agent_uses_the_profile_consistently(tmp_path, monkeypatch):
    """lean 下 ctx["tools"] 与 executor.tool_map 必须**同时**少掉那 6 个。

    只少一边的两种情形都不会报错：
      ctx 有、executor 没有 → 模型调了报「工具不存在」，白耗一轮
      ctx 没有、executor 有 → 工具隐藏但仍可调用，统计里看不出来
    """
    monkeypatch.setenv(ENV_VAR, "lean")
    from agent.create_agent import _build_agent

    rt = _build_agent(tmp_path, tmp_path)
    visible = {t["function"]["name"] for t in rt.context["tools"]}
    executable = set(rt.executor.tool_map)

    assert dropped_names("lean") & visible == set()
    assert dropped_names("lean") & executable == set()
    assert visible == executable, "看得见的和能执行的必须是同一套"
    assert "goal_complete" in visible
    assert rt.context["tool_profile"] == "lean"
    assert set(rt.context["tools_dropped"]) == dropped_names("lean")


def test_build_agent_full_registers_everything(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    from agent.create_agent import _build_agent

    rt = _build_agent(tmp_path, tmp_path)
    visible = {t["function"]["name"] for t in rt.context["tools"]}
    from tools import get_tools
    expected = {t.name for t in get_tools()} | {
        "goal_complete", "complete_task", "git_commit", "run_tests", "run_project", "ask_user", "calculate", "scratch_check",
        "memory_read", "memory_write", "memory_search", "memory_list",
    }
    assert visible == expected == set(rt.executor.tool_map)
    assert rt.context["tools_dropped"] == []
