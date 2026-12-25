import os
import subprocess
import sys

import pytest

from agent.contracts import PlanProgress, contract_id
from agent.create_agent import _build_agent, goal_message
from evals.dev_acceptance.repository_runtime import configure_repository_tools, repository_spec, seed_feedback
from tools.verification.behavior_review import behavior_inventory, compare_behaviors
from tools.executor import ToolCall
from tools.verification.pytest_capture import ObservedResult, command_result, instrument
from tools.workspace_policy import WorkspacePolicy


def test_public_observer_exercises_inner_case_and_outer_oracle(tmp_path):
    source = '''
def test_renamed(pytester):
    pytester.makepyfile("import pytest\\ndef test_inner(request):\\n request.node.add_marker(pytest.mark.xfail())\\n assert False")
    result = pytester.runpytest()
    result.assert_outcomes(xfailed=1)

def test_weaker(pytester):
    pytester.makepyfile("import pytest\\ndef test_inner(request):\\n request.node.add_marker(pytest.mark.xfail())\\n assert False")
    result = pytester.runpytest()
    assert result.ret == 0

def test_static(pytester):
    pytester.makepyfile("import pytest\\n@pytest.mark.xfail\\ndef test_inner(): assert False")
    pytester.runpytest().assert_outcomes(xfailed=1)
'''
    (tmp_path / "test_public.py").write_text(source, encoding="utf-8")
    argv, marker = instrument([sys.executable, "-m", "pytest", "-q", "-p", "pytester", "test_public.py"],
                              behavior_profile="pytest-dynamic-xfail")
    proc = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, timeout=45,
                          env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-4000:]
    result = command_result(proc, marker)
    original, weaker, static = result.observation["items"]
    before = behavior_inventory({"items": [original]})
    assert list(before["witnesses"]) == ["call_xfail"] and before["complete"]
    for other in (weaker, static):
        after = behavior_inventory({"items": [other]})
        assert not after["complete"]
        assert compare_behaviors(before, after)[0]["status"] == "unconfirmed"


@pytest.mark.parametrize("required", [[], ["call_xpass"]])
def test_only_explicit_current_behavior_can_block_submission(tmp_path, monkeypatch, required):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    repo = {"kind": "test_generation", "variant": "candidate", "observe_regression": True, "docker_image": "mock",
            "behavior_profile": "pytest-dynamic-xfail", "required_behaviors": required}
    policy = WorkspacePolicy("src", True, (), ("tests",))
    spec = repository_spec(root, "Review these tests", policy, repo)
    runtime = _build_agent(root, root)
    runtime.goal.reset(spec.objective, spec)
    configure_repository_tools(runtime, spec, repo, tmp_path)
    if required:
        assert contract_id(spec) != contract_id(repository_spec(root, spec.objective, policy, {**repo, "required_behaviors": []}))
        assert "call_xpass" in goal_message(runtime.goal)["content"]
    path = "tests/test_generated.py"
    behaviors = ["call_xfail", "call_xpass"]

    def run(command, cwd, timeout):
        if "-m pytest" not in command:
            return 0, ""
        row = {"nodeid": path + "::test_bug", "file": path, "failure_kind": "assertion",
               "phases": {s: {"outcome": "failed" if s == "call" else "passed", "xfail": False}
                          for s in ("setup", "call", "teardown")},
               "behavior_review": {"complete": True, "witnesses": [
                   {"behavior": key, "file": path, "line": 1} for key in behaviors]}}
        return ObservedResult(1, "1 failed", {"items": [row], "collection_errors": []})

    runtime.context["public_validation_runner"] = run
    def call(tool, **kwargs):
        result = runtime.executor.execute(ToolCall(tool, tool, kwargs))
        assert not result.is_error, result.content
        return result

    seed_feedback(runtime, {path: "def test_bug(): assert False\n"}, submit=False)
    runtime.goal.progress = PlanProgress.from_dict(spec.plan, runtime.goal.progress.to_dict())
    behaviors.pop()
    call("write", path=path, content="def test_regression(): assert False\n")
    verified = call("run_tests", paths=path)
    rows = verified.metadata["behavior_review"]
    assert [(r["status"], r["required"]) for r in rows] == [("retained", False), ("no_longer_observed", bool(required))]
    receipt = call("complete_task", step_id=0, artifacts=[path])
    if required:
        assert "required behaviors: call_xpass" in receipt.content
        assert runtime.goal.progress.index == 0
        call("goal_complete")
        assert runtime.goal.active
        behaviors.append("call_xpass")
        call("run_tests", paths=path)
        receipt = call("complete_task", step_id=0, artifacts=[path])
    assert receipt.metadata.get("step_receipt")
    call("goal_complete")
    assert runtime.goal.outcome == "done"
    assert runtime.goal.completion["verification"]["behavior_review"][-1]["required"] == bool(required)
