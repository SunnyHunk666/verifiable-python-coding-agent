import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.create_agent import _build_agent, goal_message
from evals.dev_acceptance.repository_runtime import configure_repository_tools, repository_spec, seed_feedback
from tools.executor import ToolCall
from tools.verification.pytest_capture import ObservedResult, command_result, instrument
from tools.verification.regression_evidence import buggy_observation, paired_observation
from tools.workspace_policy import WorkspacePolicy


FILE = "tests/test_issue.py"


def item(call, *, filename=FILE, setup="passed", teardown="passed", xfail=False, kind=None):
    phases = {name: {"outcome": status, "xfail": xfail and name == "call"}
              for name, status in (("setup", setup), ("call", call), ("teardown", teardown)) if status}
    row = {"nodeid": filename + "::test_issue", "file": filename, "phases": phases}
    if kind:
        row["failure_kind"] = kind
    return row


@pytest.mark.parametrize("items, code, errors, status", [
    ([item("passed")], 0, [], "all_passed"),
    ([item(None, setup="failed")], 1, [], "fixture_error"),
    ([item("failed", teardown="failed")], 1, [], "fixture_error"),
    ([item("skipped")], 0, [], "missing_test_body"),
    ([item("skipped", xfail=True)], 0, [], "missing_test_body"),
    ([item("passed", xfail=True)], 0, [], "missing_test_body"),
    ([item("failed")], 1, [], "unclassified_failure"),
    ([item("passed"), item("skipped")], 0, [], "no_failing_body"),
    ([], 5, [], "invalid_run"),
    ([item("failed")], 1, ["collection failed"], "invalid_run"),
    ([item("failed", filename="another.py")], 1, [], "different_files"),
])
def test_unusable_observations(items, code, errors, status):
    trial = {"items": items, "exit_code": code, "collection_errors": errors}
    assert buggy_observation(trial, [FILE])["status"] == status


@pytest.mark.parametrize("kind,status", [("assertion", "assertion_failed_then_passed"),
                                          ("exception", "exception_then_passed")])
def test_pair_requires_same_nodes_and_clean_fix(kind, status):
    buggy = {"items": [item("failed", kind=kind)], "exit_code": 1}
    fixed = {"items": [item("passed")], "exit_code": 0}
    assert paired_observation(buggy, fixed, [FILE])["status"] == status
    fixed["items"].append({**item("passed"), "nodeid": FILE + "::test_additional"})
    assert paired_observation(buggy, fixed, [FILE])["status"] == status
    fixed["items"][0]["nodeid"] += "_different"
    assert paired_observation(buggy, fixed, [FILE])["status"] == "fixed_did_not_confirm"


def test_real_pytest_reports_body_exception_and_strict_xpass(tmp_path):
    filename = "test_issue.py"
    (tmp_path / filename).write_text(
        "import pytest\n"
        "def test_assertion(): assert False\n"
        "def test_error(): raise ValueError('bad value')\n"
        "@pytest.mark.xfail(strict=True)\ndef test_unexpected_pass(): pass\n", encoding="utf-8")
    argv, marker = instrument([sys.executable, "-m", "pytest", "-q", filename])
    run = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, timeout=20)
    result = command_result(run, marker)
    assert result.code == 1
    rows = result.observation["items"]
    assert [i.get("failure_kind") for i in rows] == ["assertion", "exception", None]
    assert buggy_observation({"exit_code": 1, "items": [rows[-1]]}, [filename])["status"] == "unclassified_failure"


def test_regression_contract_rechecks_all_artifacts_and_inputs(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("x = 0\n", encoding="utf-8")
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    repo = {"kind": "test_generation", "variant": "candidate", "observe_regression": True, "docker_image": "mock"}
    policy = WorkspacePolicy("app.py", True, (), ("tests",))
    with pytest.raises(ValueError):
        repository_spec(root, "write a regression test", policy, {**repo, "docker_image": None})
    spec = repository_spec(root, "write a regression test", policy, repo)
    runtime = _build_agent(root, root)
    runtime.goal.reset(spec.objective, spec)
    configure_repository_tools(runtime, spec, repo, tmp_path)
    assert "run_tests" in runtime.executor.tool_map
    assert runtime.executor.tool_map["run_tests"].parameters["required"] == ["paths"]
    assert "buggy version" in goal_message(SimpleNamespace(spec=spec, text=spec.objective))["content"]
    rows = []

    def run(command, cwd, timeout):
        if "-m pytest" in command:
            return ObservedResult(1, "1 failed in 0.1s", {"items": rows, "collection_errors": []})
        return 0, ""

    runtime.context["public_validation_runner"] = run
    def execute(tool, **args):
        return runtime.executor.execute(ToolCall(tool, tool, args))

    def submit(*files):
        return execute("complete_task", step_id=0, artifacts=list(files), evidence="I verified it").content

    source = ('def test_issue(pytester):\n    result = pytester.runpytest("-rx")\n'
              '    result.assert_outcomes(xpassed=1)\n    result.stdout.fnmatch_lines(["XPASS *"])\n')
    written = execute("write", path=FILE, content=source)
    assert written.metadata["test_output_hints"][0]["line"] == 4
    assert f"{FILE}:4" in written.content
    assert "Run run_tests" in submit(FILE)
    assert execute("run_tests").is_error
    assert execute("run_tests", paths=FILE + "::test_issue").is_error
    assert execute("run_tests", paths="app.py").is_error
    rows.append(item("failed", kind="assertion"))
    run_result = execute("run_tests", paths=FILE)
    assert run_result.metadata["buggy_regression"]["status"] == "call_failed"
    assert run_result.metadata["test_output_hints"] == written.metadata["test_output_hints"]
    runtime.context["pytest_output_hints"] = False
    seed = seed_feedback(runtime, {FILE: source}, submit=False)
    assert seed["output_hints"] == [] and "Review the stdout" not in seed["run_tests"]
    assert seed["observation"] == run_result.metadata["buggy_regression"]
    assert "complete_task" not in seed and runtime.goal.progress.index == 0
    runtime.context["pytest_output_hints"] = True
    edited = execute("edit", path=FILE, old_text='"-rx"', new_text='"-rX"')
    assert not edited.is_error and "test_output_hints" not in edited.metadata
    assert "test_output_hints" not in execute("run_tests", paths=FILE).metadata
    second = "tests/test_other.py"
    execute("write", path=second, content="def test_other(): pass\n")
    execute("run_tests", paths=FILE)
    assert "all changed" in submit(FILE)
    assert "missing_test_body" in submit(FILE, second)
    rows.append(item("passed", filename=second))
    execute("run_tests", paths=f"{FILE} {second}")
    assert "submitted" in submit(FILE, second)
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    assert "changed" in execute("goal_complete").content
    assert runtime.goal.active and runtime.goal.progress.index == 0
    execute("run_tests", paths=f"{FILE} {second}")
    submit(FILE, second)
    execute("goal_complete")
    assert runtime.goal.outcome == "done"
    verification = runtime.goal.completion["verification"]
    assert verification["buggy_regression"]["status"] == "call_failed" and not verification["current"]
