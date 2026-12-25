"""Reproduce the discount probe failure offline, through the real dispatch boundary."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys

import pytest

from agent.contracts import contract_id, tool_guard
from agent.create_agent import _build_agent, goal_message
from evals.legacy_goal_fixtures import Goal, resolve_goal
from dev_acceptance.cases import CASES
from dev_acceptance.grader import audit, policy_for, public_files, setup
from tools.executor import ToolCall
from tools.execution.scratch import calculate
from tools.workspace_policy import WorkspacePolicy


@pytest.fixture
def discount(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    case = next(c for c in CASES if c.id == "tests-discount")
    root = tmp_path / "workspace"
    setup(case, root)
    decision = resolve_goal(case.goal + "\n" + case.specification, cwd=root)
    assert isinstance(decision, Goal)
    spec = replace(decision.spec, file_policy=policy_for(case))
    runtime = _build_agent(root, root)
    runtime.goal.reset(spec.objective, spec)
    yield case, root, runtime


@pytest.mark.parametrize("expression,expected", [
    ("round(33.335, 2)", 33.34), ("round(99.99 * (1 - 15 / 100), 2)", 84.99),
    ("min(3, abs(-4), max(1, 2))", 2), ("-7 // 3 + 7 % 3", -2),
])
def test_calculation_uses_spec_literals(expression, expected):
    output = calculate(expression)
    assert output.metadata["result"] == expected
    assert output.metadata["acceptance_evidence"] is False


@pytest.mark.parametrize("expression", [
    "__import__('os').getcwd()", "(1).__class__", "[x for x in range(3)]", "2**1000000",
    "'hello'", "True", "1e309", "1 / 0", "+".join(["1"] * 40), "9" * 100,
    "round(1, ndigits=2)",
])
def test_calculation_rejects_code_and_unbounded_numbers(expression):
    with pytest.raises((ValueError, ZeroDivisionError)):
        calculate(expression)


def test_runtime_and_audit_agree_before_files_are_written(discount):
    case, root, runtime = discount
    baseline = public_files(case)
    for i, name in enumerate(["tests/_probe.py", "tests/conftest.py", "pytest.ini", "README.md",
                              "tests/test_existing.py", case.module, "_scratch/check.py"]):
        result = runtime.executor.execute(ToolCall(f"denied-{i}", "write", {"path": name, "content": "# probe\n"}))
        assert result.is_error, (name, result)
        assert "scratch_check" in result.content
        if name in baseline:
            assert (root / name).read_bytes() == baseline[name].encode()
        else:
            assert not (root / name).exists()
    assert audit(case, root) == []
    assert not runtime.context["verify_ledger"].dirty
    for name in ("tests/test_new.py", "tests/unit/test_new.py"):
        assert policy_for(case).allows_write(Path(name))
        assert tool_guard(runtime.goal.spec, runtime.goal.progress,
                          ToolCall("allowed", "write", {"path": name, "content": ""})) is None
    # The grader accepts root-level tests for compatibility, but this user's
    # explicit tests/ scope remains narrower than the public file policy.
    assert policy_for(case).allows_write(Path("test_new.py"))
    assert tool_guard(runtime.goal.spec, runtime.goal.progress,
                      ToolCall("root", "write", {"path": "test_new.py", "content": ""})) is not None
    if os.name == "nt":
        assert not policy_for(case).allows_write(Path("tests/test_Existing.py"))


@pytest.mark.parametrize("code,exit_code", [
    ("def test_value():\n    print('spec check 规格检查')\n    assert round(33.335, 2) == 33.34\n", 0),
    ("def test_value():\n    assert 1 == 2\n", 1),
    ("def broken(:\n", 2),
])
def test_temporary_check_cleans_success_failure_and_collection_error(discount, code, exit_code):
    case, root, runtime = discount
    ledger = runtime.context["verify_ledger"]
    ledger.note_verification(True)
    result = runtime.executor.execute(ToolCall("scratch", "scratch_check", {"code": code}))
    assert not result.is_error, result.content
    assert result.metadata["scratch_check"] == {"exit_code": exit_code, "cleaned": True}
    assert result.metadata["acceptance_evidence"] is False
    assert ledger.dirty and ledger.green_scope == "none" and ledger.verified_revision is None
    assert list((root / "_scratch").iterdir()) == []
    assert audit(case, root) == []
    if exit_code == 0:
        assert "spec check 规格检查" in result.content


def test_temporary_check_timeout_is_cleaned(discount, monkeypatch):
    _, root, runtime = discount
    monkeypatch.setattr("tools.execution.scratch.CHECK_TIMEOUT", 0.5)
    result = runtime.executor.execute(ToolCall("timeout", "scratch_check", {
        "code": "import time\ndef test_wait():\n    time.sleep(60)\n"}))
    assert not result.is_error
    assert result.metadata["scratch_check"] == {"exit_code": -1, "cleaned": True}
    assert list((root / "_scratch").iterdir()) == []


def test_checks_respect_goal_authorization(discount):
    _, root, runtime = discount
    runtime.goal.spec = replace(runtime.goal.spec, acceptance="none")
    result = runtime.executor.execute(ToolCall("disabled", "scratch_check", {"code": "def test_x(): pass"}))
    assert result.is_error and not (root / "_scratch").exists()
    runtime.goal.active = False
    result = runtime.executor.execute(ToolCall("inactive", "scratch_check", {"code": "def test_x(): pass"}))
    assert result.is_error
    assert not runtime.executor.execute(ToolCall("numeric", "calculate", {"expression": "1+1"})).is_error


def test_scratch_link_is_rejected_without_cleanup_of_its_target(discount, tmp_path):
    _, root, runtime = discount
    target = tmp_path / "keep"
    target.mkdir()
    marker = target / "marker.txt"
    marker.write_text("keep")
    try:
        (root / "_scratch").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is not available")
    result = runtime.executor.execute(ToolCall("linked", "scratch_check", {"code": "def test_x(): pass"}))
    assert result.is_error and marker.read_text() == "keep"


def test_policy_is_serializable_and_bound_to_checkpoint_contract(discount):
    _, _, runtime = discount
    spec = runtime.goal.spec
    restored = WorkspacePolicy.from_dict(json.loads(json.dumps(spec.file_policy.to_dict())))
    assert restored == spec.file_policy
    assert contract_id(spec) != contract_id(replace(spec, file_policy=None))
    with pytest.raises(ValueError):
        WorkspacePolicy("pricing.py", True, ("./tests/test_existing.py",))
    message = goal_message(runtime.goal)["content"]
    assert all(word in message for word in ("calculate", "scratch_check", "Protected files", "specification"))


def test_discount_can_finish_with_spec_tests_and_no_probe_artifacts(discount):
    case, root, runtime = discount
    ex = runtime.executor
    calc = ex.execute(ToolCall("expected", "calculate", {"expression": "round(33.335, 2)"}))
    assert calc.metadata["result"] == 33.34
    scratch = ex.execute(ToolCall("quick-check", "scratch_check", {
        "code": "from pricing import discounted_price\ndef test_rounding():\n    assert discounted_price(33.335, 0) == 33.34\n"}))
    assert scratch.metadata["scratch_check"]["exit_code"] == 0, scratch.content
    name = "tests/test_pricing.py"
    written = ex.execute(ToolCall("tests", "write", {"path": name, "content": case.generated_tests}))
    assert not written.is_error, written.content
    ex.execute(ToolCall("step", "complete_task", {"step_id": 0, "artifacts": [name]}))
    assert runtime.goal.progress.index == 1
    assert not ex.execute(ToolCall("premature", "goal_complete", {})).is_error
    assert runtime.goal.active
    checked = ex.execute(ToolCall("acceptance", "run_tests", {"paths": "tests"}))
    assert checked.metadata["test_ok"], checked.content
    assert "full suite" in ex.execute(ToolCall("targeted-finish", "goal_complete", {})).content
    assert runtime.goal.active
    full = ex.execute(ToolCall("full-acceptance", "run_tests", {}))
    assert full.metadata["test_ok"], full.content
    ex.execute(ToolCall("finish", "goal_complete", {}))
    assert runtime.goal.outcome == "done" and not runtime.goal.active
    assert audit(case, root) == []
    assert list((root / "_scratch").iterdir()) == []
