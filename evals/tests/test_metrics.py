"""metrics.py 的单元测试（纯逻辑，不依赖 LLM / Flow / 工具）。

覆盖：
  - 工具错误统计（总数 / 按名分桶 / 幻觉工具）
  - 软死循环检测（原地打转 / 周期循环 / 无进展，参数顺序无关，窗口不足）
  - 分级响应（loop_level 时间升级 / note_turn streak 复位）
  - summarize 汇总（完成率 / 死循环率 / 错误率 / 恢复率 / 分桶）
"""

import pytest

from metrics import MetricsCollector, TaskReport, summarize


def _report(task_id="t", passed=True, **kw):
    defaults = dict(task_id=task_id, passed=passed)
    defaults.update(kw)
    return TaskReport(**defaults)


# ---------------------------------------------------------------------------
# 工具错误统计
# ---------------------------------------------------------------------------

def test_record_tool_call_counts():
    mc = MetricsCollector()
    mc.record_tool_call("read", {"path": "a.py"}, is_error=False)
    mc.record_tool_call("bash", {"command": "ls"}, is_error=True)
    mc.record_tool_call("bash", {"command": "rm -rf"}, is_error=True)
    assert mc.tool_calls == 3
    assert mc.tool_errors == 2
    assert mc.tool_errors_by_name == {"bash": 2}
    assert mc.tool_error_rate == pytest.approx(2 / 3)


def test_record_hallucinated_tool():
    mc = MetricsCollector()
    mc.record_tool_call("ghost", {}, is_error=True, tool_exists=False)
    mc.record_tool_call("read", {}, is_error=False)
    assert mc.hallucinated_tools == 1
    assert mc.hallucination_rate == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# 软死循环检测
# ---------------------------------------------------------------------------

def test_detect_loop_no_repeat():
    mc = MetricsCollector()
    mc.record_tool_call("read", {"path": "a"}, False)
    mc.record_tool_call("read", {"path": "b"}, False)
    mc.record_tool_call("read", {"path": "c"}, False)
    assert mc.detect_loop() is False


def test_detect_loop_same_tool_same_args():
    mc = MetricsCollector()
    for _ in range(3):
        mc.record_tool_call("read", {"path": "a.py"}, False)
    assert mc.detect_loop() is True


def test_detect_loop_same_tool_diff_args():
    # 同名工具但参数不同 → 不算卡住
    mc = MetricsCollector()
    mc.record_tool_call("read", {"path": "a"}, False)
    mc.record_tool_call("read", {"path": "b"}, False)
    mc.record_tool_call("read", {"path": "a"}, False)  # 非连续重复
    assert mc.detect_loop() is False


def test_detect_loop_args_order_insensitive():
    # 参数键顺序不同但语义相同 → canonical 化后判为重复
    mc = MetricsCollector()
    mc.record_tool_call("grep", {"pattern": "x", "path": "d"}, False)
    mc.record_tool_call("grep", {"path": "d", "pattern": "x"}, False)
    mc.record_tool_call("grep", {"pattern": "x", "path": "d"}, False)
    assert mc.detect_loop() is True


def test_loop_pattern_returns_repeated_call():
    mc = MetricsCollector()
    for _ in range(3):
        mc.record_tool_call("bash", {"command": "pwd"}, False)
    name, args = mc.loop_pattern()
    assert name == "bash"
    assert "pwd" in args


def test_detect_loop_below_window():
    mc = MetricsCollector()
    mc.record_tool_call("read", {"path": "a"}, False)
    mc.record_tool_call("read", {"path": "a"}, False)
    assert mc.detect_loop() is False  # 只有 2 次，不满窗口 3


# ---------------------------------------------------------------------------
# 三类循环信号 + 分级响应（①②③）
# ---------------------------------------------------------------------------

def test_detect_loop_cycle_repeat():
    # 周期循环 A→B→A→B→A→B：单个 (tool,args) 不连续相同，但在窗口内反复出现
    mc = MetricsCollector()
    for _ in range(3):
        mc.record_tool_call("read", {"path": "a"}, False)
        mc.record_tool_call("bash", {"command": "ls"}, False)
    assert mc.detect_loop() is True
    # 触发源是「周期重复」，不是「原地打转」（最近 3 次并不完全相同）
    assert mc._exact_loop() is False


def test_detect_loop_no_progress_same_result():
    # 工具/参数一直在换，但结果内容始终相同 → 「无进展」判卡住
    mc = MetricsCollector()
    for name in ["bash", "grep", "read", "ls"]:
        mc.record_tool_call(name, {"k": name}, False, result_content="not found")
    assert mc.detect_loop() is True
    # 原地打转 / 周期重复都没命中，触发源是「结果指纹相同」
    assert mc._exact_loop() is False
    assert mc._repeat_loop() is False


def test_detect_loop_cycle_period_three():
    """ABCABC：每个调用只出现 2 次，频率阈值抓不到，真周期检测要抓到。"""
    mc = MetricsCollector()
    seq = [("read", {"path": "a"}),
           ("bash", {"command": "ls"}),
           ("grep", {"pattern": "x"})]
    for _ in range(2):
        for name, args in seq:
            mc.record_tool_call(name, args, False)
    assert mc._exact_loop() is False
    assert mc._repeat_loop() is False      # 每个只出现 2 次 < REPEAT_THRESHOLD
    assert mc._cycle_loop() is True
    assert mc.detect_loop() is True


def test_cycle_ignores_changing_results():
    """同样的调用序列，但结果在变（改代码后重跑测试）→ 不是循环。"""
    mc = MetricsCollector()
    seq = [("read", {"path": "a"}),
           ("bash", {"command": "pytest"}),
           ("edit", {"path": "a"})]
    for i in range(2):
        for name, args in seq:
            mc.record_tool_call(name, args, False, result_content=f"run-{i}-{name}")
    assert mc._cycle_loop() is False
    assert mc.detect_loop() is False


def test_cycle_period_two_with_stable_results():
    """ABAB 且结果稳定 = 真循环；周期 2 也要识别。"""
    mc = MetricsCollector()
    for _ in range(2):
        mc.record_tool_call("read", {"path": "a"}, False, result_content="same-a")
        mc.record_tool_call("read", {"path": "b"}, False, result_content="same-b")
    assert mc._cycle_loop() is True
    assert mc.detect_loop() is True


def test_cycle_needs_two_full_periods():
    """只有一个完整周期（ABC）不算循环 —— 可能只是正常的探索顺序。"""
    mc = MetricsCollector()
    for name, args in [("read", {"path": "a"}),
                       ("bash", {"command": "ls"}),
                       ("grep", {"pattern": "x"})]:
        mc.record_tool_call(name, args, False)
    assert mc._cycle_loop() is False


def test_cycle_can_trigger_level_one():
    """周期检测进入分级响应：先 L1 提醒，不直接硬断。"""
    mc = MetricsCollector()
    seq = [("read", {"path": "a"}),
           ("bash", {"command": "ls"}),
           ("grep", {"pattern": "x"})]
    for _ in range(2):
        for name, args in seq:
            mc.record_tool_call(name, args, False)
    assert mc.loop_level() == 1


def test_no_progress_ignores_missing_result_content():
    # 没传 result_content 的调用不参与「无进展」判定（向后兼容：旧调用只传 3 参）
    mc = MetricsCollector()
    for name in ["bash", "grep", "read", "ls"]:
        mc.record_tool_call(name, {"k": name}, False)
    assert mc.detect_loop() is False


def test_loop_level_graded_escalation():
    # 连续命中循环 → 级别随时间升级：1（提醒）→ 2（强制收敛）→ 3（硬断）
    mc = MetricsCollector()
    for _ in range(3):
        mc.record_tool_call("read", {"path": "a"}, False)
    assert mc.note_turn() == 1
    for _ in range(3):
        mc.record_tool_call("read", {"path": "a"}, False)
    assert mc.note_turn() == 2
    for _ in range(3):
        mc.record_tool_call("read", {"path": "a"}, False)
    assert mc.note_turn() == 3


def test_loop_level_no_progress_is_hard_break():
    # 无进展（结果不变）是最强信号，第一轮就直接 level 3，无需 streak 累积
    mc = MetricsCollector()
    for name in ["bash", "grep", "read", "ls"]:
        mc.record_tool_call(name, {"k": name}, False, result_content="same")
    assert mc.note_turn() == 3


def test_note_turn_resets_streak_on_progress():
    # 出现进展后 streak 复位，下次循环从 level 1 重新开始
    mc = MetricsCollector()
    for _ in range(3):
        mc.record_tool_call("read", {"path": "a"}, False)
    assert mc.note_turn() == 1
    mc.record_tool_call("write", {"path": "b"}, False)
    assert mc.note_turn() == 0


# ---------------------------------------------------------------------------
# 结构化轨迹字段（行为指标的数据来源）
# ---------------------------------------------------------------------------

def test_tool_result_step_records_structured_metadata():
    mc = MetricsCollector()
    mc.begin_step(0)
    mc.record_tool_result_step(
        "bash", '{"command": "pytest -q"}', is_error=False, exists=True,
        preview="1 failed", metadata={"exit_code": 1, "error_kind": None},
        duration_ms=1234.5, result_tail="1 failed, 2 passed",
    )
    call = mc.trace[0]["tool_calls"][0]
    assert call["exit_code"] == 1
    assert call["duration_ms"] == 1234.5
    assert call["result_tail_preview"] == "1 failed, 2 passed"


def test_missing_exit_code_stays_none_not_zero():
    """None = 未观测；0 = 测试通过。混为一谈会把旧 trace 全算成通过。"""
    mc = MetricsCollector()
    mc.begin_step(0)
    mc.record_tool_result_step("bash", "{}", False, True, "no code")
    call = mc.trace[0]["tool_calls"][0]
    assert call["exit_code"] is None
    assert call["error_kind"] is None
    assert call["file_effect"] is None


def test_verification_facts_and_runtime_events_are_structured():
    mc = MetricsCollector()
    mc.begin_step(0)
    metadata = {"revision": 4, "structured_pairs": [{"verdict": "distinguishes_change"}],
                "verification": {"commands": [{"command": "python -m pytest -q", "exit_code": 0,
                "status": "passed", "counts": {"passed": 1}, "output_tail": "large output",
                "pytest": {"items": [{"nodeid": "test_a.py::test_one", "phases": {"call": {"outcome": "passed"}}}],
                           "collection_errors": []}}]}}
    mc.record_tool_result_step("run_tests", "{}", False, True, "passed", metadata=metadata)
    mc.record_runtime_event_step({"kind": "automatic_completion", "completion_gate": {"status": "approved"}})
    call = mc.trace[0]["tool_calls"][0]
    command = call["verification"]["commands"][0]
    assert command["command"] == "python -m pytest -q" and command["counts"] == {"passed": 1}
    assert command["pytest"]["collected_nodes"] == 1 and "items" not in command["pytest"]
    assert "output_tail" not in command and call["revision"] == 4
    assert call["structured_pairs"][0]["verdict"] == "distinguishes_change"
    assert mc.trace[0]["runtime_events"][0]["completion_gate"]["status"] == "approved"
    assert len(mc.trace[0]["tool_calls"]) == 1


def test_tool_result_step_records_commit_metadata():
    """git_commit 的「提交了没 / 是否红着提交」必须进轨迹。

    数据在 ToolResult.metadata 里，但这里只拷贝白名单字段 ——
    不显式加进来，它们会在埋点这一步被静默丢掉。
    """
    mc = MetricsCollector()
    mc.begin_step(0)
    mc.record_tool_result_step(
        "git_commit", '{"message": "fix"}', is_error=False, exists=True,
        preview="已提交 abc123",
        metadata={
            "committed": True,
            "committed_while_red": True,
            "verification_ok": False,
        },
    )
    call = mc.trace[0]["tool_calls"][0]
    assert call["committed"] is True
    assert call["committed_while_red"] is True
    assert call["verification_ok"] is False


def test_commit_metadata_absent_is_none_not_false():
    """不是 git_commit 的调用 → None（未观测），不是 False。"""
    mc = MetricsCollector()
    mc.begin_step(0)
    mc.record_tool_result_step("read", "{}", False, True, "x")
    call = mc.trace[0]["tool_calls"][0]
    assert call["committed"] is None
    assert call["committed_while_red"] is None


def test_step_usage_accumulates_per_step():
    mc = MetricsCollector()
    mc.begin_step(0)
    mc.note_step_usage(100, 20)
    mc.note_step_usage(50, 5)
    assert mc.trace[0]["tokens"] == {"input": 150, "output": 25}
    mc.end_step()

    mc.begin_step(1)
    mc.note_step_usage(70, 7)
    assert mc.trace[1]["tokens"] == {"input": 70, "output": 7}
    # 上一步不被后续累加污染
    assert mc.trace[0]["tokens"] == {"input": 150, "output": 25}


def test_step_usage_without_open_step_is_ignored():
    mc = MetricsCollector()
    mc.note_step_usage(10, 1)
    assert mc.trace == []


# ---------------------------------------------------------------------------
# summarize 汇总
# ---------------------------------------------------------------------------

def test_summarize_pass_rate():
    reports = [
        _report("a", passed=True, tool_calls=3),
        _report("b", passed=False, tool_calls=2),
        _report("c", passed=True, tool_calls=5),
    ]
    s = summarize(reports)
    assert s["n_tasks"] == 3
    assert s["task_pass_rate"] == pytest.approx(2 / 3)


def test_summarize_loop_rate_hard_signal():
    reports = [
        _report("a", passed=False, outcome="max_steps"),
        _report("b", passed=True),
    ]
    assert summarize(reports)["loop_rate"] == pytest.approx(0.5)


def test_summarize_loop_rate_soft_signal():
    reports = [
        _report("a", passed=False, loop_detected=True),
        _report("b", passed=True),
    ]
    assert summarize(reports)["loop_rate"] == pytest.approx(0.5)


def test_summarize_tool_error_rate():
    reports = [
        _report("a", tool_calls=4, tool_errors=1),
        _report("b", tool_calls=6, tool_errors=2),
    ]
    assert summarize(reports)["tool_error_rate"] == pytest.approx(3 / 10)


def test_summarize_errors_by_name_aggregates():
    reports = [
        _report("a", tool_errors_by_name={"bash": 2, "read": 1}),
        _report("b", tool_errors_by_name={"bash": 1}),
    ]
    assert summarize(reports)["tool_errors_by_name"] == {"bash": 3, "read": 1}


def test_summarize_gate_and_commit_metrics():
    """闸门拒绝 / 绿信号来源 / 红着提交 —— 三个 P2 字段都要汇总。

    这三项都是「以前只能从轨迹文本里猜」的事实；不汇总等于没测。
    """
    reports = [
        _report("a", verify_gate_rejections=1, green_scope="full",
                git_commits=1, committed_while_red=1),
        _report("b", verify_gate_rejections=2, green_scope="targeted",
                git_commits=1, committed_while_red=0),
        _report("c", green_scope="none"),
    ]
    s = summarize(reports)
    assert s["verify_gate_rejections"] == 3
    assert s["tasks_gate_rejected"] == 2
    assert s["green_full"] == 1
    assert s["green_targeted"] == 1
    assert s["git_commits"] == 2
    assert s["committed_while_red"] == 1
    assert s["tasks_committed_while_red"] == 1


def test_summarize_avg_steps_excludes_partial_reports():
    """超时报告的 steps=0 是占位值，不能当真实步数参与平均。

    Flow 的节点跃迁计数在子进程内存里，超时被 kill 后拿不回来，
    报告只能写 0 + metrics_partial。混进分母 = 把「没测到」算成
    「一步没走」，且只会向下偏。
    """
    reports = [
        _report("a", steps=10),
        _report("b", steps=20),
        _report("c", steps=0, meta={"metrics_partial": True}),
    ]
    s = summarize(reports)
    assert s["avg_steps"] == pytest.approx(15.0)
    assert s["steps_measured_tasks"] == 2
    assert s["steps_unmeasured_tasks"] == 1


def test_summarize_avg_steps_none_when_nothing_measured():
    """一个可测样本都没有 → None，而不是 0.0。"""
    reports = [_report("a", steps=0, meta={"metrics_partial": True})]
    s = summarize(reports)
    assert s["avg_steps"] is None
    assert s["steps_measured_tasks"] == 0
    assert s["steps_unmeasured_tasks"] == 1


def test_summarize_avg_steps_uses_complete_reports():
    reports = [_report("a", steps=7), _report("b", steps=9)]
    s = summarize(reports)
    assert s["avg_steps"] == pytest.approx(8.0)
    assert s["steps_measured_tasks"] == 2
    assert s["steps_unmeasured_tasks"] == 0


def test_summarize_recovery_rate():
    reports = [
        _report("a", tool_errors=1, passed=True),    # 出错但恢复
        _report("b", tool_errors=2, passed=False),   # 出错没恢复
        _report("c", tool_errors=0, passed=True),    # 没出错
    ]
    assert summarize(reports)["recovery_rate"] == pytest.approx(0.5)


def test_summarize_recovery_no_errors_defaults_1():
    reports = [_report("a", tool_errors=0, passed=True)]
    assert summarize(reports)["recovery_rate"] == 1.0


def test_summarize_group_by_difficulty():
    reports = [
        _report("a", passed=True, meta={"difficulty": "easy"}),
        _report("b", passed=False, meta={"difficulty": "easy"}),
        _report("c", passed=True, meta={"difficulty": "hard"}),
    ]
    s = summarize(reports, group_by="difficulty")
    assert set(s.keys()) == {"easy", "hard"}
    assert s["easy"]["task_pass_rate"] == pytest.approx(0.5)
    assert s["hard"]["task_pass_rate"] == pytest.approx(1.0)


def test_summarize_empty():
    assert summarize([]) == {}
