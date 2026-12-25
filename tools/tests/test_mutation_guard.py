"""只读边界（chat 模式）的测试。

锁住三件事：
  1. 明确的写操作被拒；
  2. 普通对话里的只读操作（读文件、ls、pytest）不被误杀；
  3. 拒绝发生在工具真正执行之前 —— 文件不能已经被写掉。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.executor import ToolCall, ToolExecutor
from tools.mutation import (
    bash_is_mutating,
    blocked_mutation_message,
    is_mutating_tool_call,
    visible_tools,
)


# ---------------------------------------------------------------------------
# 命令级判断
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "ls -la",
    "pwd",
    "cat a.py",
    "git status",
    "git diff --stat",
    "git log --oneline -5",
    "pytest -q",
    "python -m pytest tests/",
    "cd sub && pytest",
    "pytest 2>&1 | tail -20",
    'python -c "print(1 > 2)"',
])
def test_read_only_commands_are_allowed(command):
    assert not bash_is_mutating(command)


@pytest.mark.parametrize("command", [
    "rm -rf build",
    "mv a.py b.py",
    "cp a.py b.py",
    "echo x > a.py",
    "echo x >> log.txt",
    "git commit -m x",
    "git checkout -- .",
    "sed -i 's/a/b/' a.py",
    "find . -name '*.py' -delete",
    "ls | xargs rm",
    "python -c \"open('a.py','w').write('x')\"",
    "python script.py",
])
def test_mutating_or_unknown_commands_are_blocked(command):
    assert bash_is_mutating(command)


def test_tool_level_judgement():
    assert is_mutating_tool_call("write", {"path": "a.py"})
    assert is_mutating_tool_call("edit", {"path": "a.py"})
    assert is_mutating_tool_call("git_commit", {"message": "x"})
    assert is_mutating_tool_call("bash", {"command": "rm a.py"})
    assert not is_mutating_tool_call("read", {"path": "a.py"})
    assert not is_mutating_tool_call("run_tests", {})


def test_blocked_message_tells_the_model_what_to_do():
    message = blocked_mutation_message("write", {"path": "a.py"})
    assert message is not None
    assert "/goal" in message
    assert "a.py" in message
    assert blocked_mutation_message("read", {"path": "a.py"}) is None


# ---------------------------------------------------------------------------
# 工具可见性
# ---------------------------------------------------------------------------


def test_chat_hides_write_entry_points_but_keeps_read_only_tools():
    from tools.builtins import Tool

    names = ["read", "bash", "write", "edit", "git_commit", "goal_complete", "run_tests"]
    tools = [
        Tool(name=n, description="", parameters={}, fn=lambda **_: "")
        for n in names
    ]

    visible = {t.name for t in visible_tools(tools, goal_active=False)}
    assert visible == {"read", "bash", "run_tests"}

    # goal 模式下不裁剪 —— 执行边界由 mutation_guard 动态判断。
    assert {t.name for t in visible_tools(tools, goal_active=True)} == set(names)


# ---------------------------------------------------------------------------
# 执行器守卫：必须在动手之前拦
# ---------------------------------------------------------------------------


def test_guard_blocks_write_before_file_is_created(tmp_path):
    executor = ToolExecutor()
    executor.mutation_guard = lambda tc: blocked_mutation_message(
        tc.name, tc.arguments)

    target = tmp_path / "should_not_exist.py"
    result = executor.execute(ToolCall(
        id="call-1",
        name="write",
        arguments={"path": str(target), "content": "print('oops')\n"},
    ))

    assert result.is_error
    assert result.metadata["error_kind"] == "mutation_blocked"
    assert not target.exists(), "守卫必须在工具执行之前拦住"


def test_guard_allows_read(tmp_path):
    executor = ToolExecutor()
    executor.mutation_guard = lambda tc: blocked_mutation_message(
        tc.name, tc.arguments)

    target = tmp_path / "a.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    result = executor.execute(ToolCall(
        id="call-2",
        name="read",
        arguments={"path": str(target)},
    ))

    assert not result.is_error
    assert "VALUE = 1" in result.content


def test_guard_allows_read_only_bash(tmp_path):
    executor = ToolExecutor()
    executor.mutation_guard = lambda tc: blocked_mutation_message(
        tc.name, tc.arguments)

    result = executor.execute(ToolCall(
        id="call-3",
        name="bash",
        arguments={"command": "echo hello"},
    ))

    assert not result.is_error
    assert "mutation_blocked" not in result.metadata


def test_guard_blocks_mutating_bash(tmp_path):
    executor = ToolExecutor()
    executor.mutation_guard = lambda tc: blocked_mutation_message(
        tc.name, tc.arguments)

    target = tmp_path / "evil.txt"
    result = executor.execute(ToolCall(
        id="call-4",
        name="bash",
        arguments={"command": f"echo hacked > {target}"},
    ))

    assert result.is_error
    assert result.metadata["error_kind"] == "mutation_blocked"
    assert not target.exists()


def test_build_agent_wires_guard_and_chat_visibility(tmp_path):
    """接线的回归锁：两个开关都必须挂在真正的 runtime 上。

    踩过的是「模块写好了、测试也过了，但 create_agent 没接」这类
    静默失效 —— 单独测 visible_tools / blocked_mutation_message
    都绿，真实对话仍然能写文件。
    """
    from agent.create_agent import _build_agent, _set_goal_mode

    runtime = _build_agent(tmp_path, tmp_path)
    _set_goal_mode(runtime, False)

    visible = {t["function"]["name"] for t in runtime.context["tools"]}
    assert "write" not in visible
    assert "goal_complete" not in visible

    target = tmp_path / "wired.py"
    result = runtime.executor.execute(ToolCall(
        id="call-5",
        name="write",
        arguments={"path": str(target), "content": "x = 1\n"},
    ))
    assert result.is_error
    assert not target.exists()

    # goal 模式放行同一个调用，证明拦截来自 mode，不是路径/参数错误。
    runtime.goal.active = True
    _set_goal_mode(runtime, True)
    allowed = runtime.executor.execute(ToolCall(
        id="call-6",
        name="write",
        arguments={"path": str(target), "content": "x = 1\n"},
    ))
    assert not allowed.is_error
    assert target.exists()
