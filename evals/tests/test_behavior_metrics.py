"""behavior_metrics.py 的单元测试（纯逻辑，不调用 LLM）。

重点覆盖三件容易写错的事：
  1. 动作分类的**优先级**（`pytest ... > log` 是测试，不是写文件）
  2. 错误动力学按**轮次**窗口算，级联与恢复互斥
  3. 旧 trace 没有 exit_code 时不能假装知道测试结果
"""

import json

import pytest

from behavior_metrics import (
    BOOLEAN_METRICS,
    _file_metrics,
    _is_gate_rejection,
    _is_scratch_path,
    analyze_trace,
    bootstrap_median_diff,
    cliffs_delta,
    classify_call,
    compare_groups,
    load_rows,
)


def _call(name, **arguments):
    return {"name": name, "arguments": json.dumps(arguments), "is_error": False}


def _write_trace(tmp_path, steps):
    path = tmp_path / "t.trace.jsonl"
    path.write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in steps) + "\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# 动作分类
# ---------------------------------------------------------------------------

def test_classify_precedence_test_before_shell_mutation():
    # `pytest ... > log` 同时命中了重定向，但意图是测试
    assert classify_call(_call("bash", command="pytest -q > out.log")) == "test"
    assert classify_call(_call("bash", command="python -m pytest tests/")) == "test"
    assert classify_call(_call("run_tests")) == "test"


def test_classify_explore_and_modify_tools():
    assert classify_call(_call("read", path="a.py")) == "explore"
    assert classify_call(_call("grep", pattern="x")) == "explore"
    assert classify_call(_call("edit", path="a.py")) == "modify"
    assert classify_call(_call("bash", command="sed -i 's/a/b/' a.py")) == "shell_modify"
    assert classify_call(_call("goal_complete")) == "control"


def test_classify_repro_vs_plain_shell():
    assert classify_call(_call("bash", command="python repro.py")) == "repro"
    # 只读查看算探索，不是「其它 shell」
    assert classify_call(_call("bash", command="git diff")) == "explore"
    assert classify_call(_call("bash",
                               command="sleep 1")) == "shell_other"


def test_classify_bash_readonly_as_explore():
    assert classify_call(_call(
        "bash", command='cd repo && sed -n 320,360p src/app.py')) == "explore"
    assert classify_call(_call(
        "bash", command='grep -rn "skip" src | head -40')) == "explore"
    assert classify_call(_call(
        "bash", command='git log --oneline -20 && echo "---" && git status')) == "explore"
    # `sed -i` 是修改，不是探索
    assert classify_call(_call(
        "bash", command="sed -i 's/a/b/' src/app.py")) == "shell_modify"
    # 混了写操作就不是纯探索
    assert classify_call(_call(
        "bash", command="grep x a.py && rm a.py")) == "shell_modify"


def test_classify_web_search_is_not_explore():
    assert classify_call(_call("search", query="pytest fixture API")) == "web"


def test_gate_rejection_by_marker_or_structured_field():
    marker = {"name": "goal_complete", "result_preview": "你还不能收工：还没验证"}
    structured = {"name": "goal_complete", "gate": "rejected", "result_preview": ""}
    ok = {"name": "goal_complete", "result_preview": "已完成"}
    assert _is_gate_rejection(marker)
    assert _is_gate_rejection(structured)
    assert not _is_gate_rejection(ok)


# ---------------------------------------------------------------------------
# 单条轨迹
# ---------------------------------------------------------------------------

def test_analyze_trace_actions_timing_and_recovery(tmp_path):
    steps = [
        {"seq": 1, "iteration": 0, "tool_calls": [_call("read", path="a.py")]},
        {"seq": 2, "iteration": 0, "tool_calls": [_call("read", path="b.py")]},
        {"seq": 3, "iteration": 1, "tool_calls": [_call("edit", path="a.py")]},
        {"seq": 4, "iteration": 2, "tool_calls": [
            {**_call("bash", command="pytest -q"), "exit_code": 1},
        ]},
        {"seq": 5, "iteration": 3, "tool_calls": [_call("read", path="a.py")]},
        {"seq": 6, "iteration": 4, "tool_calls": [_call("edit", path="a.py")]},
        {"seq": 7, "iteration": 5, "tool_calls": [
            {**_call("bash", command="pytest -q"), "exit_code": 0},
        ]},
        {"seq": 8, "iteration": 6, "tool_calls": [
            {"name": "goal_complete", "arguments": "{}", "is_error": False,
             "gate": "rejected", "result_preview": "你还不能收工"},
        ]},
        {"seq": 9, "iteration": 7, "tool_calls": [_call("bash", command="pytest -q")]},
        {"seq": 10, "iteration": 8, "tool_calls": [_call("goal_complete")]},
    ]
    r = analyze_trace(_write_trace(tmp_path, steps))

    assert r["calls"] == 10
    assert (r["explore"], r["modify"], r["test"]) == (3, 2, 3)
    assert r["first_modify_pct"] == pytest.approx(3 / 10)
    assert r["distinct_reads_before_edit"] == 2
    assert r["tests_after_last_edit"] is True

    # 有 exit_code 才看得到「测试跑了但失败」
    assert r["test_results_known"] == 2
    assert r["test_failures"] == 1

    # 两个可观测错误（测试失败 + 门禁拒绝），窗口内都没有再出错
    assert r["observable_errors"] == 2
    assert r["cascade_rate"] == 0.0
    assert r["recovery_rate_any"] == 1.0
    assert r["recovery_rate_same_tool"] == 1.0
    assert r["gate_rejections"] == 1
    assert r["recovery_strategies"] == {"switch_tool": 2}


def test_cascade_and_recovery_are_complementary(tmp_path):
    steps = [
        {"tool_calls": [{**_call("bash", command="pytest"), "exit_code": 1}]},
        {"tool_calls": [{**_call("bash", command="pytest"), "exit_code": 1}]},
        {"tool_calls": [{**_call("bash", command="pytest"), "exit_code": 0}]},
    ]
    r = analyze_trace(_write_trace(tmp_path, steps))
    # 第一次错误后 3 轮内仍有错误 → 级联；第二次错误后已恢复
    assert r["observable_errors"] == 2
    assert r["cascade_rate"] == pytest.approx(0.5)
    assert r["recovery_rate_any"] == pytest.approx(0.5)


def test_old_trace_without_exit_code_marks_test_result_unknown(tmp_path):
    steps = [
        {"tool_calls": [_call("bash", command="pytest")]},
        {"tool_calls": [_call("bash", command="pytest")]},
    ]
    r = analyze_trace(_write_trace(tmp_path, steps))
    assert r["test_results_known"] == 0
    assert r["test_failures"] == 0
    assert r["observable_errors"] == 0
    assert r["cascade_rate"] is None


def test_run_tests_with_test_ok_is_counted(tmp_path):
    """run_tests 没有单一 exit_code，但有工具自己给出的 test_ok。"""
    steps = [
        {"tool_calls": [
            {"name": "run_tests", "arguments": "{}", "is_error": False,
             "test_ok": False},
        ]},
        {"tool_calls": [_call("edit", path="a.py")]},
    ]
    r = analyze_trace(_write_trace(tmp_path, steps))
    assert r["test_results_known"] == 1
    assert r["test_failures"] == 1
    assert r["observable_errors"] == 1


def test_scratch_files_excluded_from_repo_edit_metrics(tmp_path):
    steps = [
        {"tool_calls": [_call("read", path="src/app.py")]},
        {"tool_calls": [_call("write", path="_scratch/repro.py", content="x")]},
        {"tool_calls": [_call("edit", path="src/app.py", old_text="a", new_text="b")]},
    ]
    r = analyze_trace(_write_trace(tmp_path, steps))
    assert r["files_edited"] == 2
    assert r["scratch_files"] == 1
    assert r["repo_files_edited"] == 1
    assert r["edit_without_read"] == 0
    assert r["test_files_edited"] == 0


def test_is_scratch_path():
    assert _is_scratch_path("_scratch/repro.py")
    assert _is_scratch_path("scratch/check.py")
    assert _is_scratch_path("repro.py")
    assert _is_scratch_path("verify_6240.py")
    assert not _is_scratch_path("src/app.py")
    assert not _is_scratch_path("tests/test_app.py")


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------

def test_cliffs_delta_extremes_and_ties():
    assert cliffs_delta([3], [1]) == 1.0
    assert cliffs_delta([1], [3]) == -1.0
    assert cliffs_delta([1, 2, 3], [1, 2, 3]) == 0.0
    # 2 胜 1 平 1 负 → (2-1)/(2*2)
    assert cliffs_delta([2, 3], [1, 3]) == pytest.approx(0.25)


def test_bootstrap_ci_is_ordered_and_deterministic():
    a = [1.0, 2.0, 3.0, 4.0]
    b = [0.0, 1.0, 2.0, 3.0]
    lo1, hi1 = bootstrap_median_diff(a, b, n_boot=500, seed=7)
    lo2, hi2 = bootstrap_median_diff(a, b, n_boot=500, seed=7)
    assert (lo1, hi1) == (lo2, hi2)
    assert lo1 <= hi1


def test_compare_groups_reports_boolean_rates():
    passed = [{"tests_after_last_edit": True}, {"tests_after_last_edit": False}]
    failed = [{"tests_after_last_edit": True}, {"tests_after_last_edit": True}]
    m = compare_groups(passed, failed)["tests_after_last_edit"]
    assert "tests_after_last_edit" in BOOLEAN_METRICS
    assert m["rate_pass"] == pytest.approx(0.5)
    assert m["rate_fail"] == pytest.approx(1.0)


def test_compare_groups_skips_missing_metric():
    m = compare_groups([{"calls": 3}], [{"calls": 4}])["tokens_input"]
    assert m["pass"] is None
    assert m["cliffs_delta"] is None


def test_file_metrics_against_gold_and_scratch():
    row = {"edited_paths": ["src/a.py", "_scratch/repro.py"]}
    m = _file_metrics(row, {"src/a.py", "src/c.py"})
    assert m["gold_files"] == 2
    assert m["file_precision"] == 1.0
    assert m["file_recall"] == 0.5


# ---------------------------------------------------------------------------
# 数据对齐（防止报告与轨迹错配）
# ---------------------------------------------------------------------------

def test_load_rows_refuses_report_without_run_id(tmp_path):
    report = tmp_path / "eval.json"
    report.write_text(json.dumps({"meta": {}, "tasks": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="run_id"):
        load_rows([report])


def test_load_rows_flags_call_count_mismatch(tmp_path):
    trace = tmp_path / "task-a.trace.jsonl"
    trace.write_text(json.dumps(
        {"tool_calls": [_call("read", path="a.py")]}) + "\n", encoding="utf-8")
    report = tmp_path / "eval.json"
    report.write_text(json.dumps({
        "meta": {},
        "tasks": [{"task_id": "task-a", "passed": False, "outcome": "done",
                   "tool_calls": 5}],
    }), encoding="utf-8")
    rows = load_rows([report], traces_dir=tmp_path)
    assert rows[0]["trace_found"] is True
    assert rows[0]["trace_mismatch"] is True


def test_generated_task_does_not_use_swebench_gold_patch(tmp_path):
    """降维任务改的是独立文件，原 SWE-bench 的 gold.patch 不能拿来算精度。"""
    trace = tmp_path / "task-a.trace.jsonl"
    trace.write_text(json.dumps(
        {"tool_calls": [_call("write", path="standalone.py", content="x")]}
    ) + "\n", encoding="utf-8")
    report = tmp_path / "eval.json"
    report.write_text(json.dumps({
        "meta": {},
        "tasks": [{"task_id": "task-a", "passed": True, "outcome": "done",
                   "meta": {"source": "swe-bench-auto"}, "tool_calls": 1}],
    }), encoding="utf-8")
    grader = tmp_path / "grader" / "task-a"
    grader.mkdir(parents=True)
    (grader / "gold.patch").write_text(
        "diff --git a/src/app.py b/src/app.py\n+++ b/src/app.py\n",
        encoding="utf-8")
    rows = load_rows([report], traces_dir=tmp_path, grader_root=tmp_path / "grader")
    assert rows[0]["gold_files"] is None
    assert rows[0]["file_precision"] is None
