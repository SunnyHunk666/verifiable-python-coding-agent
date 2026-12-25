"""bash 的默认超时预算 —— 不传 timeout 时不能无限等，也不能被 executor 静默放弃。

背景（2026-11-05 三次真实运行）：
    5 次 `Tool 'bash' timed out after 30s` 里有 2 次模型根本没传 timeout。
    旧行为是 bash 给 subprocess 传 None（永不超时），executor 30s 就放弃等待：
    模型拿到一句没有输出的超时，pytest 还在后台跑，结果被丢弃。
    默认预算让 bash 自己先超时，返回 exit_code=-1 + "Command timed out"。

这里锁住三件事：
  ① bash() 不传 timeout 时落到 DEFAULT_TIMEOUT，而不是 None
  ② 显式传的值（含模型传的）原样生效；0 / 负数按「没传」处理
  ③ 工具注册声明与 bash() 的默认值一致，executor 的预算 = 它 + 宽限
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from tools.builtins.bash import DEFAULT_TIMEOUT, bash
from tools.builtins.tool_def import get_builtin_tools
from tools.executor import TOOL_TIMEOUT_GRACE, _resolve_timeout

# `tools.builtins.__init__` 把同名函数 `bash` 挂到了包上，
# `import tools.builtins.bash as m` 拿到的是函数而不是模块（Python 的
# `import a.b.c as x` 走 getattr）。要打补丁必须从 sys.modules 取模块。
bash_mod = sys.modules["tools.builtins.bash"]


@pytest.fixture
def captured(monkeypatch, tmp_path):
    """拦截真正的 subprocess 调用，只记录传进去的 timeout。"""
    seen: list[float | None] = []

    def fake_do_exec(command, timeout, work_dir):
        seen.append(timeout)
        return subprocess.CompletedProcess(args=[command], returncode=0,
                                           stdout="ok", stderr="")

    monkeypatch.setattr(bash_mod, "_do_exec", fake_do_exec)
    return seen, tmp_path


def test_bash_uses_default_timeout_when_omitted(captured):
    seen, tmp = captured
    bash(command="echo hi", cwd=str(tmp))
    assert seen == [DEFAULT_TIMEOUT]


def test_subprocess_timeout_reports_uncertain_effects(tmp_path, monkeypatch):
    from tools.executor import ToolCall, ToolExecutor

    def expire(command, timeout, work_dir):
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(bash_mod, "_do_exec", expire)
    executor = ToolExecutor()
    result = executor.execute(ToolCall("shell", "bash", {"command": "echo hi", "cwd": str(tmp_path)}))
    assert result.is_error and result.metadata["side_effect_unknown"]
    assert executor.uncertain_call == "shell"


@pytest.mark.parametrize("value", [None, 0, -1])
def test_missing_or_invalid_timeout_falls_back(captured, value):
    seen, tmp = captured
    bash(command="echo hi", timeout=value, cwd=str(tmp))
    assert seen == [DEFAULT_TIMEOUT]


def test_explicit_timeout_is_passed_through(captured):
    seen, tmp = captured
    bash(command="echo hi", timeout=42, cwd=str(tmp))
    assert seen == [42]


def test_bash_tool_declares_the_same_default():
    tools = {t.name: t for t in get_builtin_tools()}
    assert tools["bash"].timeout == DEFAULT_TIMEOUT


def test_bash_schema_tells_the_model_how_to_pick_a_timeout():
    """模型没有「这条命令要跑多久」的先验，描述里要给锚点。"""
    tools = {t.name: t for t in get_builtin_tools()}
    desc = tools["bash"].parameters["properties"]["timeout"]["description"]
    assert str(DEFAULT_TIMEOUT) in desc
    assert "1800" in desc


def test_executor_budget_leaves_room_for_bash_to_fire_first():
    """executor 必须比 bash 晚，否则模型拿到的是「工具超时」而非命令输出。"""
    tools = {t.name: t for t in get_builtin_tools()}
    budget = _resolve_timeout(tools["bash"], {"command": "pytest -q"})
    assert budget == DEFAULT_TIMEOUT + TOOL_TIMEOUT_GRACE
    assert budget > DEFAULT_TIMEOUT


def test_model_can_raise_the_budget():
    tools = {t.name: t for t in get_builtin_tools()}
    budget = _resolve_timeout(tools["bash"], {"command": "pytest -q", "timeout": 1800})
    assert budget > 1800          # 1800 + 宽限
