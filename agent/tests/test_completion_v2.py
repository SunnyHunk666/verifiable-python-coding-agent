from pathlib import Path
from dataclasses import replace
import subprocess

import pytest

from agent.contracts import make_complete_task_tool, PlanProgress, build_plan, tool_guard
from agent.create_agent import GoalState, make_goal_complete_tool
from agent.goal_resolver import GoalSpec
from tools.executor import ToolCall
from tools.git_boundary import initialize_public_repo, verify_git_root, clean_git_env
from tools.verification.run_tests import VerifyLedger, make_run_tests_tool, verification_details
from tools.verification.verify import CheckOutcome, VerifyReport


def state(root):
    plan = build_plan("add helper and write tests", "write", "create", ("app.py",), "tests")
    goal = GoalState()
    tasks = list(plan.tasks)
    tasks[1] = replace(tasks[1], constraints=(*tasks[1].constraints, "reuse_existing_tests"))
    goal.reset("task", GoalSpec("task", "write", root, plan=replace(plan, tasks=tuple(tasks))))
    return goal, VerifyLedger()


def test_step_completion_is_idempotent_and_existing_tests_can_be_reused(tmp_path):
    goal, ledger = state(tmp_path)
    goal.progress.remember_artifact(tmp_path, tmp_path / "app.py")
    (tmp_path / "app.py").write_text("x=1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_app.py").write_text("def test_x():\n    assert True\n")
    ledger.note_mutation("write", {})
    from tools.verification.verification_cache import fingerprint
    ledger.note_verification(True, scope="full")
    ledger.last_verification = {"test_ok": True, "verify_scope": "full", "revision": ledger.revision}
    ledger.workspace_evidence = (tmp_path.resolve(), fingerprint(tmp_path, bounded=False), (), str(goal.generation))
    tool = make_complete_task_tool(goal, ledger)
    tool.execute(step_id=0, artifacts=["app.py"])
    assert goal.progress.index == 1
    duplicate = tool.execute(step_id=0, artifacts=["app.py"])
    assert duplicate.metadata["idempotent"] and goal.progress.index == 1
    tool.execute(step_id=1, artifacts=["tests/test_app.py"], evidence="already added and verified")
    assert goal.progress.index == 2
    make_goal_complete_tool(goal, ledger=ledger).execute()
    assert goal.outcome == "done" and not goal.active
    assert goal.progress.receipts["1"]["artifacts"]


def test_goal_completion_never_silently_advances_a_writing_step(tmp_path):
    goal, ledger = state(tmp_path)
    output = make_goal_complete_tool(goal, ledger=ledger).execute()
    assert "complete_task" in output and goal.progress.index == 0 and goal.active
    assert "Cannot skip" in make_complete_task_tool(goal, ledger).execute(step_id=1)
    assert "List" in make_complete_task_tool(goal, ledger).execute(step_id=0)


def test_edit_after_verification_invalidates_the_revision(tmp_path):
    ledger = VerifyLedger()
    ledger.note_verification(True)
    old = ledger.verified_revision
    ledger.note_mutation("edit", {})
    assert ledger.revision > old and ledger.verified_revision is None
    restored = VerifyLedger()
    restored.restore(ledger.snapshot())
    assert restored.revision == ledger.revision and restored.dirty


@pytest.mark.parametrize("output,expected", [("3 passed, 2 skipped in 0.1s", {"passed":3,"skipped":2}),
                                              ("1 failed, 2 passed in 1.0s", {"failed":1,"passed":2}),
                                              ("custom plugin output", None)])
def test_summary_counts_are_parsed_or_left_unknown(output, expected):
    report = VerifyReport(outcomes=[CheckOutcome("python -m pytest -q", True, output, exit_code=0)])
    assert verification_details(report)["commands"][0]["counts"] == expected


def test_directory_tests_return_real_output_and_counts(tmp_path, monkeypatch):
    import os,sys
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent)+os.pathsep+os.environ.get("PATH", ""))
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_ok.py").write_text("def test_ok():\n    assert True\n")
    ledger = VerifyLedger()
    result = make_run_tests_tool(tmp_path, ledger).execute(paths="tests")
    assert result.metadata["test_ok"] and "1 passed" in str(result)
    assert "退出码: 0" in str(result)
    assert ledger.verified_revision == ledger.revision


def test_skipped_only_does_not_verify_code(tmp_path):
    (tmp_path / "test_skip.py").write_text("import pytest\n@pytest.mark.skip\ndef test_skip():\n    pass\n")
    ledger = VerifyLedger()
    result = make_run_tests_tool(tmp_path, ledger).execute(paths="test_skip.py")
    assert not result.metadata["test_ok"] and ledger.green_scope == "none"
    assert "未验证" in str(result)


def test_real_git_repo_does_not_discover_parent_or_obey_git_dir_override(tmp_path, monkeypatch):
    (tmp_path / "README.md").write_text("parent")
    initialize_public_repo(tmp_path)
    child = tmp_path / "child"
    child.mkdir()
    (child / ".git").mkdir()
    with pytest.raises(ValueError):
        verify_git_root(child)
    (child / ".git").rmdir()
    (child / "app.py").write_text("x=1\n")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))
    initialize_public_repo(child)
    verify_git_root(child, env=clean_git_env())
    log = subprocess.run(["git", "-C", str(child), "ls-tree", "--name-only", "HEAD"],
                         env=clean_git_env(),capture_output=True,text=True,check=True).stdout
    assert log.strip() == "app.py"
    goal, ledger = state(child)
    assert tool_guard(goal.spec, goal.progress, ToolCall("git", "bash", {"command":"git status"}))


@pytest.mark.parametrize("metrics", [False, True])
def test_terminal_tool_on_last_allowed_step_never_calls_model_again(tmp_path, monkeypatch, metrics):
    from agent.create_agent import _build_agent, run_goal
    runtime = _build_agent(tmp_path, tmp_path)
    runtime.goal.reset("say hello")
    if metrics:
        from evals.metrics import MetricsCollector
        runtime.context["metrics_collector"] = MetricsCollector()
    calls = []
    def model(**kwargs):
        calls.append(True)
        assert len(calls) == 1, "model was called after goal completion"
        return {"role": "assistant", "content": "done", "tool_calls": [
            {"id": "finish", "type": "function", "function": {"name": "goal_complete", "arguments": "{}"}}]}
    monkeypatch.setattr("agent.runtime.chat_node.call_llm", model)
    runtime.flow.DEFAULT_MAX_STEPS = 2
    run_goal(runtime.flow, runtime.goal, runtime=runtime)
    assert runtime.goal.outcome == "done" and not runtime.goal.active
    assert len(calls) == 1 and runtime.flow.last_steps == 2
