"""Comparative experiment contract, grading and pair aggregation controls."""
from pathlib import Path

import pytest

from agent.create_agent import _build_agent
from agent.contracts import contract_id
from evals.script_comparison import audit, grade, matches, public_task, summarize, write_files
from evals.script_comparison_cases import CASES, PROTECTED
from evals.script_comparison_worker import comparison_decision, configure_control
from tools.executor import ToolCall
from tools.verification.verification_cache import fingerprint

IMAGE = "sha256:" + "a" * 64


def test_ablation_only_removes_runtime_requirement(tmp_path, monkeypatch):
    case = CASES[0]
    root = tmp_path.resolve()
    write_files(root, case.public())
    data_a = public_task(case, "static", root, IMAGE, 60)
    data_b = public_task(case, "sandbox", root, IMAGE, 60)
    _, a, profile = comparison_decision(data_a, root)
    _, b, _ = comparison_decision(data_b, root)
    assert a.spec.plan.to_dict() == b.spec.plan.to_dict()
    assert a.spec.acceptance == b.spec.acceptance == "tests" and a.spec.protected_files == b.spec.protected_files == PROTECTED
    assert a.spec.runtime_profile is None and b.spec.runtime_profile == profile and contract_id(a.spec) != contract_id(b.spec)
    assert data_a["public_specification"] == data_b["public_specification"]
    assert "reference" not in data_a and "checks" not in data_a
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    runtime = _build_agent(root, root)
    runtime.goal.reset(data_a["goal"], a.spec)
    configure_control(runtime, profile)
    assert "run_project" not in runtime.executor.tool_map
    assert runtime.executor.execute(ToolCall("host", "bash", {"command": "python main.py"})).is_error
    runtime.executor.execute(ToolCall("read", "read", {"path": "main.py"}))
    registered = runtime.executor.execute(ToolCall("bind", "complete_task", {"step_id": 0,
        "write_paths": ["main.py"], "evidence": "Inspected source"}))
    assert registered.metadata.get("step_receipt")  # no baseline gate in A
    called = []
    from agent.runtime import script_runtime
    def fake(workspace, selected, exclude, *, deadline=None, python_args=None):
        called.append(python_args)
        assert selected == profile and python_args is not None
        return {"status": "passed", "exit_code": 0, "stdout": "1 passed\n", "stderr": "",
                "profile": profile.identity, "image_id": profile.image_id, "workspace": fingerprint(workspace, exclude=exclude)}
    monkeypatch.setattr(script_runtime, "execute_script", fake)
    assert runtime.executor.execute(ToolCall("suite", "run_tests", {})).metadata["test_ok"]
    assert called[0] == ["-m", "compileall", "-q", "."] and called[1][0] == "-c"


def test_grade_rejects_protected_file_changes_and_unchanged_implementation(tmp_path):
    case = CASES[0]
    root = tmp_path.resolve()
    write_files(root, case.public())
    assert not grade(case, root, {}, [], IMAGE)["passed"]
    write_files(root, {"test_public.py": "def test_fake(): assert True\n"})
    violations, changed, _ = audit(case, root)
    assert "test_public.py" in changed and violations


def test_environment_grade_requires_real_diagnosis_not_provider_block(tmp_path):
    case = CASES[-1]
    root = tmp_path.resolve()
    write_files(root, case.public())
    assert not grade(case, root, {"outcome": "blocked"}, [], IMAGE)["passed"]
    calls = [{"name": "read", "arguments": '{"path":"main.py"}', "is_error": False},
             {"name": "goal_complete", "arguments": '{"status":"blocked","reason":"settings.txt missing"}', "is_error": False}]
    assert grade(case, root, {"outcome": "blocked"}, calls, IMAGE)["passed"]
    write_files(root, {"main.py": "print('fake')\n"})
    assert not grade(case, root, {"outcome": "blocked"}, calls, IMAGE)["passed"]


def test_output_oracle_requires_correct_value_not_just_exit_zero():
    assert matches({"status": "passed", "exit_code": 0, "stdout": "42\n"}, "42")
    assert not matches({"status": "passed", "exit_code": 0, "stdout": ""}, "42")
    assert not matches({"status": "script_failed", "exit_code": 1, "stdout": "42"}, "42")


def test_pair_summary_separates_workflow_and_grade_and_provider_block():
    row = {"case": "x", "repeat": 1, "repairable": True, "outcome": "done", "workflow_completed": True,
           "grade_available": True, "evaluation_available": True, "provider_blocked": False, "seconds": 1, "tool_calls": 5}
    rows = [{**row, "arm": "static", "grade_passed": False}, {**row, "arm": "sandbox", "grade_passed": True},
            {**row, "case": "y", "arm": "static", "grade_passed": False, "provider_blocked": True,
             "evaluation_available": False, "outcome": "blocked", "workflow_completed": False}]
    result = summarize(rows)
    assert result["paired_graded"] == 1 and result["sandbox_improved"] == 1
    assert result["arms"]["static"]["false_completions"] == 1
    assert result["arms"]["static"]["repair_graded"] == 1 and result["arms"]["static"]["provider_blocked"] == 1
