"""工具执行器（tools/executor.py）的单元测试。

聚焦方案 A 的核心逻辑：
  - 错误分类（_is_retryable_tool_error）
  - 指数退避 + 抖动（_retry_delay）
  - 超时下沉到 execute 层（_execute_with_timeout）
  - 可重试错误的自动重试（execute，exclusive 不重试）
以及工具分类（_classify_calls）和结果截断等确定性逻辑。
全部不依赖真实 LLM，也不发起真实工具调用。
"""

import time

import pytest

from tools.executor import (
    ToolExecutor,
    ToolCall,
    _is_retryable_tool_error,
    _resolve_timeout,
    _retry_delay,
    MAX_CALL_TIMEOUT,
    PER_CALL_TIMEOUT,
    TOOL_MAX_RETRIES,
    TOOL_TIMEOUT_GRACE,
)


class FakeTool:
    """轻量假工具：默认每次抛 TimeoutError，可注入 fn 定制行为。

    `parameters` / `timeout` 默认不设置：真实的第三方工具也未必有这两个属性，
    `_resolve_timeout` 必须对这种工具退回到默认预算而不是 AttributeError。
    """

    def __init__(self, name, parallelism="safe", fn=None, parameters=None, timeout=None):
        self.name = name
        self.parallelism = parallelism
        self.calls = 0
        self._fn = fn
        if parameters is not None:
            self.parameters = parameters
        if timeout is not None:
            self.timeout = timeout

    def execute(self, **kwargs):
        self.calls += 1
        if self._fn is not None:
            return self._fn()
        raise TimeoutError("simulated timeout")


def make_executor(**tools):
    """构造 ToolExecutor 并注入假工具（覆盖真实 tool_map 中的同名项）。"""
    executor = ToolExecutor()
    executor.tool_map.update(tools)
    return executor


@pytest.fixture
def no_sleep(monkeypatch):
    """让退避立即返回 0，重试测试不真实 sleep。"""
    monkeypatch.setattr("tools.executor._retry_delay", lambda attempt: 0)


# ---------------------------------------------------------------------------
# 错误分类 _is_retryable_tool_error
# ---------------------------------------------------------------------------

def test_is_retryable_timeout_and_connection():
    assert _is_retryable_tool_error(TimeoutError("t")) is True
    assert _is_retryable_tool_error(ConnectionError("c")) is True


def test_is_retryable_deterministic():
    assert _is_retryable_tool_error(ValueError("bad arg")) is False
    assert _is_retryable_tool_error(FileNotFoundError("nope")) is False
    assert _is_retryable_tool_error(KeyError("k")) is False


# ---------------------------------------------------------------------------
# 退避 _retry_delay
# ---------------------------------------------------------------------------

def test_retry_delay_bounds():
    # base=1.0：attempt=0 → [0.5,1.5]，attempt=1 → [1.0,3.0]，attempt=2 → [2.0,6.0]
    for _ in range(200):
        assert 0.5 <= _retry_delay(0) <= 1.5
        assert 1.0 <= _retry_delay(1) <= 3.0
        assert 2.0 <= _retry_delay(2) <= 6.0


def test_retry_delay_cap():
    # 大 attempt 会被 cap 到 60s
    for _ in range(100):
        assert _retry_delay(20) <= 60.0
        assert _retry_delay(100) <= 60.0


# ---------------------------------------------------------------------------
# execute() 重试行为
# ---------------------------------------------------------------------------

def test_execute_retry_exhausted(no_sleep):
    # safe 工具连续超时 → 重试耗尽，共执行 TOOL_MAX_RETRIES + 1 次，返回错误
    tool = FakeTool("flaky", "safe")
    ex = make_executor(flaky=tool)
    r = ex.execute(ToolCall(id="1", name="flaky", arguments={}))
    assert r.is_error is True
    assert tool.calls == TOOL_MAX_RETRIES + 1


def test_execute_no_retry_on_deterministic(no_sleep):
    # 确定性错误（ValueError）→ 不重试，只执行 1 次
    def raise_value_error():
        raise ValueError("bad arg")

    tool = FakeTool("bad", "safe", fn=raise_value_error)
    ex = make_executor(bad=tool)
    r = ex.execute(ToolCall(id="1", name="bad", arguments={}))
    assert r.is_error is True
    assert tool.calls == 1


def test_execute_exclusive_no_retry(no_sleep):
    # exclusive 工具即使超时也不重试（幂等保护），只执行 1 次
    tool = FakeTool("write_like", "exclusive")
    ex = make_executor(write_like=tool)
    r = ex.execute(ToolCall(id="1", name="write_like", arguments={}))
    assert r.is_error is True
    assert tool.calls == 1


def test_execute_success_after_retry(no_sleep):
    # 首次超时 → 自动重试后成功
    state = {"n": 0}

    def flaky_fn():
        state["n"] += 1
        if state["n"] == 1:
            raise TimeoutError("first fail")
        return "hello"

    tool = FakeTool("flaky", "safe", fn=flaky_fn)
    ex = make_executor(flaky=tool)
    r = ex.execute(ToolCall(id="1", name="flaky", arguments={}))
    assert r.is_error is False
    assert r.content == "hello"
    assert tool.calls == 2


def test_execute_unknown_tool():
    # 工具不存在 → 返回错误（不抛异常）
    ex = make_executor()
    r = ex.execute(ToolCall(id="1", name="nope", arguments={}))
    assert r.is_error is True
    assert "not found" in r.content


def test_timeout_raises(monkeypatch):
    # 真正超时（工具卡住超过 PER_CALL_TIMEOUT）→ 被翻译成 TimeoutError → 重试耗尽
    monkeypatch.setattr("tools.executor.PER_CALL_TIMEOUT", 0.05)
    monkeypatch.setattr("tools.executor._retry_delay", lambda attempt: 0)

    def slow_fn():
        time.sleep(0.2)
        return "done"

    tool = FakeTool("slow", "safe", fn=slow_fn)
    ex = make_executor(slow=tool)
    r = ex.execute(ToolCall(id="1", name="slow", arguments={}))
    assert r.is_error is True
    assert "timed out" in r.content.lower()
    assert tool.calls == TOOL_MAX_RETRIES + 1


def test_timed_out_exclusive_call_remains_unresolved_and_blocks_new_writes(tmp_path, monkeypatch):
    from threading import Event
    from agent.persistence.checkpoint import SideEffectJournal

    monkeypatch.setattr("tools.executor.PER_CALL_TIMEOUT", 0.2)
    release, finished = Event(), Event()

    def slow_write():
        release.wait(3)
        (tmp_path / "late.txt").write_text("late", encoding="utf-8")
        finished.set()

    slow = FakeTool("write", "exclusive", fn=slow_write)
    next_write = FakeTool("edit", "exclusive")
    ex = make_executor(write=slow, edit=next_write)
    journal = ex.side_effect_journal = SideEffectJournal(tmp_path / "journal.jsonl")
    try:
        result = ex.execute(ToolCall("timed", "write", {}))
        assert result.is_error and result.metadata["side_effect_unknown"]
        assert [record["id"] for record in journal.unresolved()] == ["timed"]
        assert "timed" not in journal.replayable()
        assert ex.execute(ToolCall("next", "edit", {})).metadata["error_kind"] == "uncertain_side_effect"
        assert next_write.calls == 0 and not (tmp_path / "late.txt").exists()
    finally:
        release.set()
        finished.wait(3)
        journal.close()
    assert (tmp_path / "late.txt").read_text(encoding="utf-8") == "late"


# ---------------------------------------------------------------------------
# 超时预算 _resolve_timeout
#
# 2026-11-05 真实轨迹：agent 传 `timeout: 1800` 跑 pytest，
# 仍然被 `Tool 'bash' timed out after 30s` 砍掉 —— bash() 实现了这个参数、
# schema 也暴露了它，只有 executor 没看。接口上「可配」不等于链路生效。
# ---------------------------------------------------------------------------

def test_timeout_defaults_to_per_call_timeout():
    assert _resolve_timeout(FakeTool("plain"), {}) == PER_CALL_TIMEOUT


def test_call_level_timeout_overrides_default():
    tool = FakeTool("bash", parameters={"properties": {"timeout": {}}})
    assert _resolve_timeout(tool, {"timeout": 600}) == 600 + TOOL_TIMEOUT_GRACE


def test_tool_declared_timeout_is_a_floor():
    # 模型把工具的预算改小没有意义：工具知道自己至少需要多久。
    tool = FakeTool("run_tests", parameters={"properties": {"timeout": {}}},
                    timeout=900)
    assert _resolve_timeout(tool, {"timeout": 10}) == 900 + TOOL_TIMEOUT_GRACE


def test_timeout_is_clamped_to_max():
    # 没有上限 = 把 kill 权交给外层超时，连输出都拿不到。
    tool = FakeTool("bash", parameters={"properties": {"timeout": {}}})
    assert _resolve_timeout(tool, {"timeout": 10 ** 9}) == (
        MAX_CALL_TIMEOUT + TOOL_TIMEOUT_GRACE)


@pytest.mark.parametrize("bad", [0, -5, "30s", None, True, float("nan")])
def test_unusable_timeout_falls_back_to_default(bad):
    tool = FakeTool("bash", parameters={"properties": {"timeout": {}}})
    assert _resolve_timeout(tool, {"timeout": bad}) == PER_CALL_TIMEOUT


def test_call_timeout_ignored_when_tool_does_not_declare_it():
    # 参数没声明却认它，等于让一个会抛 TypeError 的参数影响调度。
    assert _resolve_timeout(FakeTool("read"), {"timeout": 600}) == PER_CALL_TIMEOUT


def test_stage_timeout_covers_longest_tool_budget():
    """阶段兜底不能比本批里最长的工具预算还短。"""
    from tools.executor import PARALLEL_TIMEOUT, _stage_timeout

    run_tests = FakeTool("run_tests", "safe", timeout=900)
    calls = [(0, ToolCall(id="1", name="run_tests", arguments={})),
             (1, ToolCall(id="2", name="read", arguments={}))]
    assert _stage_timeout(calls, {"run_tests": run_tests}) == 900 + TOOL_TIMEOUT_GRACE


def test_stage_timeout_never_below_default():
    from tools.executor import PARALLEL_TIMEOUT, _stage_timeout

    calls = [(0, ToolCall(id="1", name="read", arguments={}))]
    assert _stage_timeout(calls, {}) == PARALLEL_TIMEOUT


def test_execute_honors_call_level_timeout(monkeypatch):
    """端到端回归：模型要 1s，executor 就不能按 30s 的默认值砍。"""
    monkeypatch.setattr("tools.executor.PER_CALL_TIMEOUT", 0.05)
    monkeypatch.setattr("tools.executor._retry_delay", lambda attempt: 0)

    def slow_fn():
        time.sleep(0.2)
        return "done"

    tool = FakeTool("bash", "exclusive", fn=slow_fn,
                    parameters={"properties": {"timeout": {"type": "integer"}}})
    ex = make_executor(bash=tool)
    r = ex.execute(ToolCall(id="1", name="bash",
                            arguments={"command": "pytest -q", "timeout": 1}))
    assert r.is_error is False
    assert r.content == "done"


def test_timeout_message_tells_model_about_timeout_param(monkeypatch):
    """超时文案要给可执行的下一步，否则模型只会原样重试。"""
    monkeypatch.setattr("tools.executor.PER_CALL_TIMEOUT", 0.05)
    monkeypatch.setattr("tools.executor._retry_delay", lambda attempt: 0)
    tool = FakeTool("bash", "exclusive", fn=lambda: time.sleep(0.2),
                    parameters={"properties": {"timeout": {"type": "integer"}}})
    ex = make_executor(bash=tool)
    r = ex.execute(ToolCall(id="1", name="bash", arguments={"command": "sleep 9"}))
    assert "timed out" in r.content
    assert '"timeout"' in r.content


def test_timeout_message_has_no_hint_when_tool_cannot_take_it(monkeypatch):
    monkeypatch.setattr("tools.executor.PER_CALL_TIMEOUT", 0.05)
    monkeypatch.setattr("tools.executor._retry_delay", lambda attempt: 0)
    tool = FakeTool("read", "safe", fn=lambda: time.sleep(0.2))
    ex = make_executor(read=tool)
    r = ex.execute(ToolCall(id="1", name="read", arguments={"path": "x.py"}))
    assert '"timeout"' not in r.content


# ---------------------------------------------------------------------------
# 工具分类 _classify_calls
# ---------------------------------------------------------------------------

def test_classify_calls():
    tool_map = {
        "r": FakeTool("r", "safe"),
        "c": FakeTool("c", "caution"),
        "e": FakeTool("e", "exclusive"),
    }
    calls = [
        ToolCall(id="1", name="e", arguments={}),
        ToolCall(id="2", name="r", arguments={}),
        ToolCall(id="3", name="c", arguments={}),
    ]
    safe, caution, exclusive = ToolExecutor._classify_calls(calls, tool_map)

    assert [tc.name for _, tc in safe] == ["r"]
    assert [tc.name for _, tc in caution] == ["c"]
    assert [tc.name for _, tc in exclusive] == ["e"]
    # 原始下标正确
    assert safe[0][0] == 1
    assert caution[0][0] == 2
    assert exclusive[0][0] == 0


def test_classify_calls_unknown_tool_defaults_safe():
    # 未知工具（tool_map 里没有）兜底归为 safe
    calls = [ToolCall(id="1", name="ghost", arguments={})]
    safe, caution, exclusive = ToolExecutor._classify_calls(calls, {})
    assert [tc.name for _, tc in safe] == ["ghost"]
    assert caution == []
    assert exclusive == []


# ---------------------------------------------------------------------------
# 层 2 兜底截断
# ---------------------------------------------------------------------------

def test_truncation(monkeypatch):
    monkeypatch.setattr("tools.executor.MAX_RESULT_CHARS", 100)
    tool = FakeTool("big", "safe", fn=lambda: "x" * 500)
    ex = make_executor(big=tool)
    r = ex.execute(ToolCall(id="1", name="big", arguments={}))
    assert r.is_error is False
    assert r.content[:100] == "x" * 100
    assert "[截断]" in r.content
    assert r.metadata["truncated"] is True


# ---------------------------------------------------------------------------
# 结构化 metadata（行为指标的数据来源）
# ---------------------------------------------------------------------------

def test_bash_exit_code_is_metadata_not_is_error():
    """pytest 非零退出是**有效反馈**，不是工具故障 —— 两者必须分开。"""
    tool = FakeTool("bash", "exclusive",
                    fn=lambda: {"stdout": "", "stderr": "1 failed", "exit_code": 1})
    ex = make_executor(bash=tool)
    r = ex.execute(ToolCall(id="1", name="bash",
                            arguments={"command": "pytest -q"}))
    assert r.is_error is False          # 工具跑成了
    assert r.metadata["exit_code"] == 1  # 但测试失败


def test_tool_reported_error_keeps_exit_code():
    tool = FakeTool("bash", "exclusive",
                    fn=lambda: {"stdout": "", "stderr": "blocked",
                                "exit_code": -2, "is_error": True})
    ex = make_executor(bash=tool)
    r = ex.execute(ToolCall(id="1", name="bash", arguments={"command": "rm -rf /"}))
    assert r.is_error is True
    assert r.metadata["exit_code"] == -2
    assert r.metadata["explicit_error"] is True


def test_write_metadata_detects_created_file(tmp_path):
    target = tmp_path / "new_module.py"
    tool = FakeTool("write", "exclusive", fn=lambda: "ok")
    ex = make_executor(write=tool)
    r = ex.execute(ToolCall(id="1", name="write", arguments={
        "path": str(target), "content": "print('hi')\n",
    }))
    effect = r.metadata["file_effect"]
    assert effect["created"] is True
    assert effect["bytes"] == len("print('hi')\n".encode())


def test_edit_metadata_marks_existing_file_and_line_delta(tmp_path):
    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    tool = FakeTool("edit", "exclusive",
                    fn=lambda: {"message": "ok", "first_changed_line": 1})
    ex = make_executor(edit=tool)
    r = ex.execute(ToolCall(id="1", name="edit", arguments={
        "path": str(target), "old_text": "a\n", "new_text": "a\nb\n",
    }))
    effect = r.metadata["file_effect"]
    assert effect["created"] is False
    assert effect["first_changed_line"] == 1
    assert effect["lines_added"] == 1


def test_registered_edit_tool_dispatches_batch_and_records_line_counts(tmp_path):
    from tools.builtins.tool_def import get_builtin_tools

    target = tmp_path / "app.py"
    target.write_bytes(b"x = 1\n\ny = 2\nz = 3\n")
    tool = next(tool for tool in get_builtin_tools() if tool.name == "edit")
    ex = make_executor(edit=tool)
    result = ex.execute(ToolCall(id="1", name="edit", arguments={
        "path": str(target),
        "replacements": [
            {"old_text": "x = 1", "new_text": "x = 1\nflag = True"},
            {"old_text": "y = 2\nz = 3", "new_text": "y = 3"},
        ],
    }))
    assert not result.is_error, result.content
    assert target.read_bytes() == b"x = 1\nflag = True\n\ny = 3\n"
    effect = result.metadata["file_effect"]
    assert effect["first_changed_line"] == 2
    assert effect["lines_added"] == effect["lines_removed"] == 1


def test_exception_records_error_kind():
    def boom():
        raise ValueError("bad arg")

    tool = FakeTool("bad", "safe", fn=boom)
    ex = make_executor(bad=tool)
    r = ex.execute(ToolCall(id="1", name="bad", arguments={}))
    assert r.metadata["error_kind"] == "ValueError"


def test_duration_is_measured():
    tool = FakeTool("slowish", "safe", fn=lambda: "ok")
    ex = make_executor(slowish=tool)
    r = ex.execute(ToolCall(id="1", name="slowish", arguments={}))
    assert r.duration_ms > 0


def test_unknown_tool_metadata():
    ex = make_executor()
    r = ex.execute(ToolCall(id="1", name="nope", arguments={}))
    assert r.metadata["error_kind"] == "tool_not_found"


def test_tooloutput_metadata_is_merged_without_changing_content():
    from tools.builtins.tool_def import ToolOutput

    tool = FakeTool("run_tests", "safe",
                    fn=lambda: ToolOutput("[验证失败] 1 failed", {"test_ok": False}))
    ex = make_executor(run_tests=tool)
    r = ex.execute(ToolCall(id="1", name="run_tests", arguments={}))
    assert r.content == "[验证失败] 1 failed"      # 对 LLM 仍是普通字符串
    assert r.metadata["test_ok"] is False
