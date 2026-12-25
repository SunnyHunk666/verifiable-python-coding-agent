"""Regression for batch arithmetic, formula paths, verification reuse and real summaries."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from agent.verification.completion_summary import completion_report
from agent.create_agent import _build_agent
from agent.planning.targets import _extract_paths
from evals.legacy_goal_fixtures import Goal, resolve_goal
from dev_acceptance.cases import CASES
from dev_acceptance.grader import policy_for, setup
from intent.signals import detect
from tools.executor import ToolCall
from tools.verification.run_tests import VerifyLedger, make_run_tests_tool
from tools.execution.scratch import calculate


def test_ordered_batch_calculation_and_single_compatibility():
    expressions = ["round(19.99*(1-15/100),2)", "round(99.99*(1-10/100),2)", "0", "-2+1"]
    output = calculate(expressions=expressions)
    assert json.loads(output) == [16.99, 89.99, 0, -1]
    assert output.metadata["results"] == [16.99, 89.99, 0, -1]
    assert output.metadata["acceptance_evidence"] is False
    assert calculate("1+1").metadata["result"] == 2


@pytest.mark.parametrize("kwargs", [{}, {"expression": "1", "expressions": ["2"]},
    {"expressions": []}, {"expressions": ["1"] * 17}, {"expressions": "1+1"},
    {"expressions": ["1+1", "__import__('os')"]}, {"expressions": ["1", "1/0"]},
    {"expressions": ["1", 2]}, {"expressions": ["1", "9" * 1025]},
    {"expressions": ["1", "2**1000000"]}])
def test_batch_rejects_invalid_requests_and_unsafe_items(kwargs):
    with pytest.raises(ValueError):
        calculate(**kwargs)


@pytest.mark.parametrize("text,expected", [
    ("给 pricing.py 补测试，公式 price*(1-percent/100)，用 round(result,2)。", ["pricing.py"]),
    ("修改 calc.py，返回 a/b，公式 price/100，表达式 total/count。", ["calc.py"]),
    ("修改 calc.py，公式 `price*(1-percent/100)`。", ["calc.py"]),
    ("修改 src/utils 中的函数", ["src/utils"]),
    ("在 data/2026 下创建 report.py", ["data/2026", "report.py"]),
    ("修改 v1/v2", ["v1/v2"]),
    ("创建 `1-percent/100` 目录", ["1-percent/100"]),
    ('修改 "C:/project/src/calc.py"', ["C:/project/src/calc.py"]),
    ('修改 "src/my files/calc.py"', ["src/my files/calc.py"]),
    ("修改 '../shared/api.py'", ["../shared/api.py"]),
])
def test_formula_paths_are_filtered_without_losing_explicit_paths(text, expected):
    assert _extract_paths(text, detect(text)) == expected


@pytest.fixture
def coding(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    case = next(c for c in CASES if c.id == "tests-discount")
    root = tmp_path / "workspace"
    setup(case, root)
    decision = resolve_goal(case.goal + "\n" + case.specification, cwd=root)
    assert isinstance(decision, Goal)
    runtime = _build_agent(root, root)
    spec = replace(decision.spec, file_policy=policy_for(case))
    runtime.goal.reset(spec.objective, spec)
    result = runtime.executor.execute(ToolCall("write", "write", {
        "path": "tests/test_pricing.py", "content": case.generated_tests}))
    assert not result.is_error, result.content
    import tools.verification.verify as verify
    original = verify.verify_changes
    invocations = []

    def spy(*args, **kwargs):
        invocations.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(verify, "verify_changes", spy)
    yield root, runtime, invocations


def run(runtime, name, **args):
    result = runtime.executor.execute(ToolCall(name, "run_tests", args))
    assert not result.is_error, result.content
    return result


def test_batch_is_available_through_contracted_dispatch(coding):
    _, runtime, _ = coding
    result = runtime.executor.execute(ToolCall("calc", "calculate", {"expressions": ["1+1", "round(33.335,2)"]}))
    assert not result.is_error and result.metadata["results"] == [2, 33.34]
    assert not any("1-percent" in str(path) for path in runtime.goal.spec.write_scope)


def test_identical_verification_reuses_actual_record_and_force_reruns(coding):
    _, runtime, calls = coding
    first = run(runtime, "first")
    second = run(runtime, "second")
    assert first.metadata["test_ok"] and first.metadata["tests_ran"]
    assert second.metadata["test_ok"] and second.metadata["verification_reused"]
    assert second.metadata["tests_ran"] is False and second.metadata["test_commands"] == 0
    assert second.metadata["verification"] == first.metadata["verification"]
    assert len(calls) == 1
    fresh = run(runtime, "fresh", force=True)
    assert fresh.metadata["tests_ran"] and not fresh.metadata["verification_reused"]
    assert len(calls) == 2


def test_different_targets_cannot_inherit_full_suite_coverage(coding):
    root, runtime, calls = coding
    run(runtime, "full")
    run(runtime, "specific", paths="tests/test_pricing.py")
    assert len(calls) == 2
    reused = run(runtime, "absolute", paths=str(root / "tests/test_pricing.py"))
    assert reused.metadata["verification_reused"] and len(calls) == 2
    reused_full = run(runtime, "full-again")
    assert reused_full.metadata["verification_reused"] and len(calls) == 2


@pytest.mark.parametrize("change", ["tool", "external", "config", "environment", "new_test"])
def test_changed_inputs_invalidate_reuse(coding, monkeypatch, change):
    root, runtime, calls = coding
    first = run(runtime, "first")
    if change == "tool":
        runtime.executor.execute(ToolCall("edit", "edit", {"path": "tests/test_pricing.py",
            "old_text": "import pytest", "new_text": "import pytest\n# revised"}))
    elif change == "external":
        with (root / "pricing.py").open("a", encoding="utf-8") as stream:
            stream.write("\n# external change\n")
    elif change == "config":
        with (root / "pytest.ini").open("a", encoding="utf-8") as stream:
            stream.write("\n# changed test configuration\n")
    elif change == "environment":
        monkeypatch.setenv("AGENT_TEST_SETTING", "changed")
    else:
        (root / "tests/test_new.py").write_text("def test_new():\n    assert True\n", encoding="utf-8")
    result = run(runtime, "after-change")
    assert result.metadata["tests_ran"] and not result.metadata["verification_reused"]
    assert result.metadata["revision"] > first.metadata["revision"]
    assert len(calls) == 2


def test_failed_rerun_cannot_reuse_older_green(coding):
    root, runtime, calls = coding
    run(runtime, "first")
    source = (root / "pricing.py").read_text(encoding="utf-8")
    (root / "pricing.py").write_text(source.replace("return round(price * (1 - percent / 100), 2)", "return 0"), encoding="utf-8")
    failed = run(runtime, "failed", force=True)
    assert not failed.metadata["test_ok"]
    again = run(runtime, "retry")
    assert not again.metadata["test_ok"] and again.metadata["tests_ran"]
    assert len(calls) == 3
    assert runtime.context["verify_ledger"].dirty


def test_recovery_retains_report_but_never_restores_executable_cache(coding):
    _, runtime, _ = coding
    run(runtime, "first")
    ledger = runtime.context["verify_ledger"]
    state = ledger.snapshot()
    assert ledger._verification_cache
    restored = VerifyLedger()
    restored.restore(json.loads(json.dumps(state)))
    assert restored.last_verification == ledger.last_verification
    assert restored._verification_cache == []
    assert not any("fingerprint" in key for key in state)


def test_workspace_changes_during_tests_cannot_produce_completion_evidence(tmp_path):
    target = tmp_path / "app.py"
    target.write_bytes(b"value = 1\n")
    ledger = VerifyLedger()

    def run_command(command, cwd, timeout):
        if command.startswith("python -m pytest "):
            target.write_bytes(b"value = 2\n")
            return 0, "1 passed in 0.01s"
        return 0, ""

    result = make_run_tests_tool(tmp_path, ledger, bind_workspace=True, run_command=run_command).execute()
    assert "changed during verification" in result
    assert result.metadata["test_ok"] is False
    assert ledger.workspace_evidence is None and ledger.dirty


def test_a_new_goal_and_legacy_tool_do_not_reuse_a_previous_task(coding):
    root, runtime, calls = coding
    run(runtime, "first")
    spec = runtime.goal.spec
    runtime.goal.reset(spec.objective, spec)
    run(runtime, "new-goal")
    assert len(calls) == 2
    tool = make_run_tests_tool(root, runtime.context["verify_ledger"])
    tool.execute()
    tool.execute()
    assert len(calls) == 4


def test_summary_uses_execution_counts_and_finishes_without_an_extra_model_turn(coding):
    _, runtime, calls = coding
    runtime.conv_mem.add_message({"role": "assistant", "content": "I'll start by looking at the workspace."})
    first = run(runtime, "first")
    result = runtime.executor.execute(ToolCall("step", "complete_task", {
        "step_id": 0, "artifacts": ["tests/test_pricing.py"], "evidence": "999 passed"}))
    assert "already passing" in result.content
    finished = runtime.executor.execute(ToolCall("finish", "goal_complete", {}))
    assert runtime.goal.outcome == "done" and len(calls) == 1
    summary = runtime.goal.completion
    assert summary == finished.metadata["completion"]
    assert summary["completed_steps"] == [0, 1]
    assert list(summary["artifacts"]) == [str(Path("tests/test_pricing.py"))]
    assert summary["verification"]["commands"] == first.metadata["verification"]["commands"]
    assert summary["verification"]["record_current"]
    assert "999 passed" not in summary["text"] and "I'll start" not in summary["text"]
    assert "2 passed" in summary["text"]
    runtime.goal.reset("new task")
    assert runtime.goal.completion is None


def test_blocked_summary_does_not_claim_stale_green(coding):
    _, runtime, _ = coding
    run(runtime, "first")
    runtime.executor.execute(ToolCall("changed", "write", {
        "path": "tests/test_pricing.py", "content": "def test_later():\n    assert False\n"}))
    result = runtime.executor.execute(ToolCall("stop", "goal_complete", {"status": "blocked", "reason": "missing local fixture"}))
    summary = result.metadata["completion"]
    assert summary["outcome"] == "blocked" and not summary["verification"]["current"]
    assert "missing local fixture" in summary["text"] and "2 passed" not in summary["text"]


def test_budget_exit_summary_is_incomplete():
    report = completion_report(SimpleNamespace(outcome="max_steps", text="write tests", progress=None, spec=None))
    assert report["outcome"] == "max_steps" and "未完成" in report["text"]
    assert not report["verification"]["current"]
