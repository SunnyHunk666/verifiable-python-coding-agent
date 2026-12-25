"""Behavioral checks for parsing, dispatch boundaries, progress and recovery."""
from __future__ import annotations

import json
import os
import sys
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.contracts import AccessScope, PlanProgress, build_plan, contract_id, tool_guard
from agent.create_agent import GoalState, _build_agent, make_goal_complete_tool, run_goal
from evals.legacy_goal_fixtures import Chat, Clarify, Goal, SessionContext, resolve_goal
from intent.taxonomy import IntentTask, TaskPlan
from tools.executor import ToolCall, ToolExecutor
from tools.verification.run_tests import VerifyLedger


def test_task_file_changes_follow_actual_writes_across_resume(project):
    from agent.persistence.recovery import checkpoint_state, restore_state, validate_state

    rt = _build_agent(project, project)
    rt.goal.reset("edit files")
    rt._contract_identity = None
    target = project / "parser.py"
    target.write_bytes(b"user_edit = 1\r\n")
    (project / "unrelated.py").write_bytes(b"user_work = 1\n")

    def call(key, tool, path, **args):
        return rt.executor.execute(ToolCall(key, tool, {"cwd": str(project), "path": path, **args}))

    assert not call("same", "write", "parser.py", content="user_edit = 1\n").is_error
    assert call("failed", "edit", "parser.py", old_text="absent", new_text="new").is_error
    assert not call("read", "read", "unrelated.py").is_error
    assert rt.goal.changed_files == [] and not rt.goal.file_changes_partial
    assert not call("edit", "edit", "parser.py", old_text="1", new_text="2").is_error
    assert not call("new", "write", "empty.txt", content="").is_error
    assert rt.goal.changed_files == ["empty.txt", "parser.py"]
    snapshot = json.loads(json.dumps(checkpoint_state(rt)))
    rt.goal.reset("edit files")
    validate_state(rt, snapshot)
    restore_state(rt, snapshot)
    assert rt.goal.changed_files == ["empty.txt", "parser.py"]
    assert not call("undo", "write", "parser.py", content="user_edit = 1\n").is_error
    result = rt.executor.execute(ToolCall("finish", "goal_complete", {"status": "blocked", "reason": "missing input"}))
    assert result.metadata["completion"]["changed_files"] == ["empty.txt"]
    assert not result.metadata["completion"]["changed_files_partial"]
    rt.goal.reset("next task")
    assert rt.goal.changed_files == []
    del snapshot["file_changes"]
    del snapshot["file_changes_partial"]
    validate_state(rt, snapshot)
    restore_state(rt, snapshot)
    assert rt.goal.changed_files == [] and rt.goal.file_changes_partial


def test_interactive_task_record_drives_followup(project, monkeypatch):
    from agent import cli, create_agent

    rt = _build_agent(project, project)
    session = SessionContext(cwd=project)
    spec = resolve_goal("修复 parser.py 的空输入问题", cwd=project).spec

    def execute_goal(flow, goal, **kwargs):
        changed = rt.executor.execute(ToolCall("write", "write", {"path": "parser.py", "content": "x = 41\n"}))
        assert not changed.is_error, changed.content
        rt.executor.execute(ToolCall("finish", "goal_complete", {"status": "blocked", "reason": "waiting"}))

    monkeypatch.setattr(cli, "run_goal", execute_goal)
    create_agent._run_goal_interactive(rt, spec.objective, spec, session)
    record = json.loads(rt.conv_mem.messages[-1]["content"].split("\n", 1)[1])
    assert record["changed_files"] == ["parser.py"] and record["outcome"] == "blocked"
    query = resolve_goal("你刚才改了哪些文件？", cwd=project, session=session)
    assert isinstance(query, Chat) and "parser.py" in query.hint
    scoped = resolve_goal("继续修改刚才改的文件", cwd=project, session=session)
    assert isinstance(scoped, Goal) and scoped.spec.scope == ("parser.py",)
    for names, partial in [(("parser.py", "other.py"), False), (("parser.py",), True), ((), False)]:
        session.changed_files, session.changed_files_partial = names, partial
        result = resolve_goal("继续修改刚才改的文件", cwd=project, session=session)
        assert isinstance(result, Clarify) and session.pending.candidates == names
    result = resolve_goal("你刚才改了哪些文件？", cwd=project.parent, session=session)
    assert isinstance(result, Chat) and session.changed_files is None


def test_shell_command_cannot_claim_a_preexisting_workspace_change(project):
    from tools.executor import ToolResult

    goal = GoalState()
    goal.reset("update files")
    call = ToolCall("shell", "bash", {"command": "touch parser.py"})
    goal.observe_file_change(call, ToolResult("shell", "blocked", True, metadata={"exit_code": -2}), project)
    assert not goal.file_changes_partial
    goal.observe_file_change(call, ToolResult("shell", "ok", metadata={"exit_code": 0}), project)
    assert goal.file_changes_partial and goal.changed_files == []


def test_reference_selection_enforced_at_tool_dispatch(project):
    reference = project / "other.py"
    reference.write_text("example = 1\n", encoding="utf-8")
    original = reference.read_bytes()
    session = SessionContext()
    assert isinstance(resolve_goal("把它改成和 other.py 一样", cwd=project, session=session), Clarify)
    spec = resolve_goal("parser.py", cwd=project, session=session).spec
    rt = _build_agent(project, project)
    rt.goal.reset(spec.objective, spec)
    def write(path):
        return rt.executor.execute(ToolCall(path, "write", {"path": path, "content": "example = 2\n"}))
    denied = write("other.py")
    assert denied.is_error and "[scope]" in denied.content and reference.read_bytes() == original
    assert not write("parser.py").is_error


@pytest.mark.parametrize("last", ["run_tests", "complete_task"])
def test_verified_plan_finishes_on_final_node(project, monkeypatch, last):
    from agent.persistence.recovery import checkpoint_state, validate_state

    runtime = _build_agent(project, project)
    spec = resolve_goal("给 parser.py 补测试，不修改实现", cwd=project).spec
    runtime.goal.reset(spec.objective, spec)
    assert not runtime.executor.execute(ToolCall("write", "write", {
        "path": "tests/test_parser.py", "content": "def test_behavior():\n    assert 'a b'.split() == ['a', 'b']\n",
    })).is_error
    runtime._contract_identity = contract_id(spec)
    assert runtime.executor.execute(ToolCall("record", "complete_task", {
        "step_id": 0, "artifacts": ["tests/test_parser.py"],
    })).metadata["step_receipt"]
    if last == "complete_task":
        assert runtime.executor.execute(ToolCall("green", "run_tests", {})).metadata["test_ok"]
    arguments = {"step_id": 1} if last == "complete_task" else {}
    calls = []

    def fake_model(**kwargs):
        calls.append(1)
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": "last", "function": {"name": last, "arguments": json.dumps(arguments)}},
        ]}

    monkeypatch.setattr("agent.runtime.chat_node.call_llm", fake_model)
    snapshots = []
    runtime.flow.on_step = lambda step, action: snapshots.append((step, action, checkpoint_state(runtime)))
    assert runtime.flow.run(None, max_steps=2)[0] == "goal_done"
    assert calls == [1] and runtime.goal.outcome == "done"
    assert runtime.goal.progress.completed == [0, 1]
    assert runtime.goal.completion["trigger"] == "verified_plan"
    assert snapshots[-1][1] == "goal_done" and not snapshots[-1][2]["goal_active"]
    runtime.goal.spec = spec
    validate_state(runtime, snapshots[-1][2])


def test_auto_completion_checks_final_batch_state(project):
    from agent.create_agent import ToolCallNode
    from agent.persistence.recovery import checkpoint_state, restore_state, validate_state

    runtime = _build_agent(project, project)
    spec = resolve_goal("给 parser.py 补测试，不修改实现", cwd=project).spec
    runtime.goal.reset(spec.objective, spec)
    assert not runtime.executor.execute(ToolCall("write", "write", {
        "path": "tests/test_parser.py", "content": "def test_behavior():\n    assert True\n",
    })).is_error
    runtime._contract_identity = contract_id(spec)
    node = ToolCallNode(runtime.context)
    assert node.exec({"tool_calls": [
        {"id": "early", "function": {"name": "run_tests", "arguments": "{}"}},
    ]})[0] == "chat"  # Tests alone cannot bypass a pending test-writing receipt.
    runtime.executor.execute(ToolCall("record", "complete_task", {
        "step_id": 0, "artifacts": ["tests/test_parser.py"],
    }))
    assert node.exec({"tool_calls": [
        {"id": "finish-step", "function": {"name": "complete_task", "arguments": '{"step_id":1}'}},
        {"id": "invalidate", "function": {"name": "scratch_check",
          "arguments": json.dumps({"code": "def test_probe():\n    assert True\n"})}},
    ]})[0] == "chat"
    assert runtime.goal.active and runtime.goal.progress.index == 2
    assert runtime.context["verify_ledger"].dirty
    saved = checkpoint_state(runtime)
    validate_state(runtime, saved)
    restore_state(runtime, saved)
    assert runtime.context["verify_ledger"].dirty
    denied = runtime.executor.execute(ToolCall("late-write", "write", {"path": "tests/test_parser.py", "content": ""}))
    assert denied.is_error
    assert node.exec({"tool_calls": [
        {"id": "recheck", "function": {"name": "run_tests", "arguments": "{}"}},
    ]})[0] == "goal_done"


@pytest.mark.parametrize(("scenario", "done"), [
    ("model_records_step", True),
    ("model_budget_exhausted", True),
    ("provider_timeout", True),
    ("scoped_feature", True),
    ("unscoped_feature", False),
    ("targeted_only", False),
    ("failed_tests", False),
    ("untracked_edit_after_tests", False),
    ("tool_edit_after_tests", False),
    ("reverted_edit", False),
    ("test_only_change", False),
    ("missing_build", False),
    ("additional_deliverable", False),
])
def test_verified_implementation_closeout(project, monkeypatch, scenario, done):
    from openai import APITimeoutError
    from httpx import Request

    from core.request_budget import RequestBudget, request_budget
    from evals.dev_acceptance.repository_runtime import repository_spec
    from tools.workspace_policy import WorkspacePolicy

    tests = project / "tests"
    tests.mkdir()
    test_input = "a b" if scenario in ("reverted_edit", "test_only_change") else "a,b"
    expected = ["a", "b"] if scenario != "failed_tests" else []
    (tests / "test_public.py").write_text(
        f"from parser import parse\n\ndef test_public():\n    assert parse({test_input!r}) == {expected!r}\n",
        encoding="utf-8",
    )
    runtime = _build_agent(project, project)
    runtime.context["public_validation_paths"] = ("tests/test_public.py",)
    policy = WorkspacePolicy("parser.py", False, ("tests/test_public.py",))
    repository = {"kind": "fix", "variant": "candidate"}
    if scenario == "missing_build":
        repository["build_profile"] = "requests-package"
    spec = repository_spec(project, "Change the parser and verify it.", policy, repository)
    if scenario in ("scoped_feature", "unscoped_feature"):
        scoped = scenario == "scoped_feature"
        plan = build_plan("Add comma support", "write", "modify", ("parser.py",) if scoped else (), "tests")
        spec = replace(spec, scope=("parser.py",) if scoped else (), file_policy=None,
                       source="intent", plan=plan, action="write", operation="modify",
                       write_scope=("parser.py",) if scoped else (".",))
    if scenario == "additional_deliverable":
        implementation, verification = spec.plan.tasks
        generation = IntentTask("write", "create", workflow="test_generation", depends_on=(0,))
        spec = replace(spec, plan=replace(spec.plan, tasks=(
            implementation, generation, replace(verification, depends_on=(1,)),
        )))
    runtime.goal.reset(spec.objective, spec)

    def tool_call(name, **arguments):
        return {"id": f"{name}-{calls}", "function": {"name": name, "arguments": json.dumps(arguments)}}

    calls = 0
    budget = RequestBudget(0, project.parent / "requests.jsonl", lambda: runtime.goal.progress.index)

    def model(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            path = "tests/test_extra.py" if scenario == "test_only_change" else "parser.py"
            change = ("def test_extra():\n    assert True\n" if scenario == "test_only_change"
                      else "def parse(text):\n    return text.replace(',', ' ').split()\n")
            actions = [tool_call("write", path=path, content=change)]
            if scenario == "reverted_edit":
                actions.append(tool_call("edit", path=path, old_text="text.replace(',', ' ')", new_text="text"))
        elif calls == 2:
            arguments = {"paths": "tests/test_public.py"} if scenario == "targeted_only" else {}
            actions = [tool_call("run_tests", **arguments)]
            if scenario == "tool_edit_after_tests":
                actions.append(tool_call("edit", path="parser.py", old_text="text.replace(',', ' ')", new_text="text"))
        elif scenario == "model_records_step":
            actions = [tool_call("complete_task", step_id=0, artifacts=["parser.py"])]
        elif scenario == "provider_timeout":
            raise APITimeoutError(request=Request("POST", "https://example.invalid"))
        else:
            if scenario == "untracked_edit_after_tests":
                (project / "parser.py").write_text("changed outside the executor\n", encoding="utf-8")
            budget.remaining()
        return {"role": "assistant", "content": "", "tool_calls": actions}

    monkeypatch.setattr("agent.runtime.chat_node.call_llm", model)
    token = request_budget.set(budget)
    try:
        run_goal(runtime.flow, runtime.goal, runtime=runtime)
    finally:
        request_budget.reset(token)
    assert calls == 3
    assert not runtime.goal.active
    if done:
        assert runtime.goal.outcome == "done"
        assert runtime.goal.progress.completed == [0, 1]
        assert runtime.goal.progress.receipts["0"]["changed_artifacts"] == ["parser.py"]
        assert runtime.goal.completion["verification"]["current"]
        expected_trigger = ("verified_plan" if scenario == "model_records_step"
                            else "verified_plan_after_model_timeout")
        assert runtime.goal.completion["trigger"] == expected_trigger
    else:
        assert runtime.goal.outcome == "error"
        assert runtime.goal.progress.completed == []
        assert runtime.goal.progress.receipts == {}


@pytest.mark.parametrize("scenario", [
    "passes", "already_submitted", "fails", "known_failure", "short_budget",
    "unregistered_suite", "test_only", "missing_build", "unknown_side_effect", "external_change",
])
def test_timeout_can_run_only_registered_public_checks(project, monkeypatch, scenario):
    import time
    from agent.completion_summary import completion_report
    from agent.create_agent import ChatNode
    from evals.dev_acceptance.repository_runtime import repository_spec
    from tools.workspace_policy import WorkspacePolicy

    tests = project / "tests"
    tests.mkdir()
    (tests / "test_public.py").write_text("def test_public():\n    pass\n", encoding="utf-8")
    policy = WorkspacePolicy("parser.py", False, ("tests/test_public.py",), ("tests",))
    repo = {"kind": "fix", "variant": "candidate"}
    if scenario == "missing_build":
        repo["build_profile"] = "requests-package"
    spec = repository_spec(project, "Change parser and verify.", policy, repo)
    runtime = _build_agent(project, project)
    runtime.goal.reset(spec.objective, spec)
    ctx = runtime.context
    ledger = ctx["verify_ledger"]
    commands = []

    def run(command, cwd, timeout):
        commands.append((command, timeout))
        if "pytest" in command:
            if scenario == "unknown_side_effect":
                raise subprocess.TimeoutExpired(command, timeout)
            if scenario in ("fails", "known_failure"):
                return 1, "1 failed in 0.01s"
            return 0, "1 passed in 0.01s"
        return 0, ""

    ctx["public_validation_paths"] = ("tests/test_public.py",)
    if scenario != "unregistered_suite":
        ctx["public_validation_runner"] = run
    ctx["closeout_deadline"] = time.monotonic() + (1 if scenario == "short_budget" else 20)
    path = "tests/test_extra.py" if scenario == "test_only" else "parser.py"
    source = "def parse(text):\n    return text.strip().split()\n"
    assert not runtime.executor.execute(ToolCall("edit", "write", {"path": path, "content": source})).is_error
    if scenario == "already_submitted":
        submitted = runtime.executor.execute(ToolCall("submit", "complete_task", {"step_id": 0, "artifacts": [path]}))
        assert "artifacts submitted" in submitted.content and "awaits full" in submitted.content
        summary = completion_report(runtime.goal, ledger)["text"]
        assert "已提交产物" in summary and "待完整验证" in summary
    if scenario == "known_failure":
        assert not runtime.executor.execute(ToolCall("prior", "run_tests", {})).metadata["test_ok"]
        commands.clear()
    if scenario == "external_change":
        assert runtime.executor.execute(ToolCall("prior", "run_tests", {})).metadata["test_ok"]
        (project / "pytest.ini").write_text("[pytest]\naddopts = -x\n", encoding="utf-8")
        commands.clear()

    def timeout(**kwargs):
        raise TimeoutError("provider timeout")

    monkeypatch.setattr("agent.runtime.chat_node.call_llm", timeout)
    if scenario in ("passes", "already_submitted", "unknown_side_effect"):
        assert ChatNode(ctx).exec(None)[0] == "goal_done"
    else:
        with pytest.raises(TimeoutError):
            ChatNode(ctx).exec(None)
    if scenario in ("short_budget", "unregistered_suite", "test_only", "known_failure", "external_change"):
        assert not commands
    else:
        assert sum("pytest" in command for command, _ in commands) == 1
        assert all(3 <= limit <= 20 for _, limit in commands)
    if scenario in ("passes", "already_submitted"):
        assert runtime.goal.outcome == "done" and runtime.goal.progress.completed == [0, 1]
        assert runtime.goal.completion["verification"]["record_current"]
    else:
        assert runtime.goal.outcome != "done"
        assert runtime.goal.progress.completed == ([0] if scenario == "missing_build" else [])
    if scenario == "unknown_side_effect":
        assert runtime.goal.outcome == "blocked" and runtime.goal.recovery_uncertain
    if scenario == "fails":
        assert "验证未通过" in completion_report(runtime.goal, ledger)["text"]
        with pytest.raises(TimeoutError):
            ChatNode(ctx).exec(None)
        assert sum("pytest" in cmd for cmd, _ in commands) == 1
    assert (project / path).read_text(encoding="utf-8") == source
    assert "active_closeout_deadline" not in ctx


@pytest.mark.parametrize("passes", [True, False])
def test_batch_verifies_then_records_both_artifact_steps(project, monkeypatch, passes):

    runtime = _build_agent(project, project)
    spec = resolve_goal("修复 parser.py 中的 bug，并补测试", cwd=project).spec
    runtime.goal.reset(spec.objective, spec)
    assert [task.workflow for task in spec.plan.tasks] == ["bugfix", "test_generation", "verification"]
    assert not runtime.executor.execute(ToolCall("implementation", "edit", {
        "path": "parser.py", "old_text": "def parse(text):", "new_text": "def parse(text: str):",
    })).is_error
    assert not runtime.executor.execute(ToolCall("test-file", "write", {
        "path": "tests/test_parser.py", "content": f"def test_behavior():\n    assert {passes!r}\n",
    })).is_error
    calls = []

    def fake_model(**kwargs):
        calls.append(1)
        actions = [("run_tests", {}),
                   ("complete_task", {"step_id": 0, "artifacts": ["parser.py"], "require_passing_tests": True}),
                   ("complete_task", {"step_id": 1, "artifacts": ["tests/test_parser.py"], "require_passing_tests": True})]
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": str(i), "function": {"name": name, "arguments": json.dumps(arguments)}}
            for i, (name, arguments) in enumerate(actions)
        ]}

    monkeypatch.setattr("agent.runtime.chat_node.call_llm", fake_model)
    action, _ = runtime.flow.run(None, max_steps=2)
    assert calls == [1]
    if passes:
        assert action == "goal_done" and runtime.goal.outcome == "done"
        assert runtime.goal.progress.completed == [0, 1, 2]
        assert runtime.goal.completion["trigger"] == "verified_plan"
    else:
        assert action == "max_steps" and runtime.goal.active
        assert runtime.goal.progress.completed == []
        assert runtime.context["verify_ledger"].dirty
        edited = runtime.executor.execute(ToolCall("correct", "edit", {
            "path": "parser.py", "old_text": "text.split()", "new_text": "text.strip().split()",
        }))
        assert not edited.is_error


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    yield


@pytest.fixture
def project(tmp_path):
    (tmp_path / "parser.py").write_text("def parse(text):\n    return text.split()\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    return tmp_path


@pytest.mark.parametrize("text", [
    "解释 parser.py 的实现，不要修改文件", "只解释 parser.py 的实现",
    "explain parser.py, do not change any files", "不要修改 parser.py",
])
def test_explanation_and_negation_never_start_writing(project, text):
    assert isinstance(resolve_goal(text, cwd=project), Chat)


@pytest.mark.parametrize("text,expected", [
    ("修复 parser.py 对空输入的错误", ["bugfix", "verification"]),
    ("给 parser.py 新增 strict 参数，并补测试", ["feature", "test_generation", "verification"]),
    ("给 parser.py 补边界测试，暂时不要改实现", ["test_generation", "verification"]),
    ("给 parser.py 补边界测试", ["test_generation", "verification"]),
    ("修复 parser.py 的错误，并把空输入用例补齐", ["bugfix", "test_generation", "verification"]),
    ("修复 parser.py，但不要把那个回归用例补上", ["bugfix", "verification"]),
])
def test_resolver_produces_consumable_plan(project, text, expected):
    result = resolve_goal(text, cwd=project)
    assert isinstance(result, Goal)
    assert [task.workflow for task in result.spec.plan.tasks] == expected
    assert TaskPlan.from_dict(result.spec.plan.to_dict()) == replace(result.spec.plan, raw_text="")


def test_invalid_dependency_and_cursor_are_rejected():
    with pytest.raises(ValueError):
        IntentTask("write", "create", depends_on=(True,))
    plan = build_plan("implement helper", "write", "create", (), "tests")
    for completed in ([1], [False], [0, 0], [0, 1, 2]):
        with pytest.raises(ValueError):
            PlanProgress(plan, completed)


@pytest.mark.parametrize("raw", ["../escape.py", "tests/../../escape.py", "*.py"])
def test_invalid_scope_rejected(project, raw):
    with pytest.raises(ValueError):
        AccessScope(project, write=(raw,))


def test_symlink_escape_rejected(project, tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "_outside")
    outside.mkdir()
    try:
        (project / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is not available")
    with pytest.raises(ValueError):
        AccessScope(project, write=("linked",))


@pytest.mark.parametrize("request_text", [
    "给 parser.py 补测试，不要改实现",
    "parser.py 读取时出错。给我一个可以复现问题的测试，保留实现原样。",
])
def test_guard_blocks_source_mutation_and_opaque_shell(project, request_text):
    result = resolve_goal(request_text, cwd=project)
    runtime = _build_agent(project, project)
    runtime.goal.reset(result.spec.objective, result.spec)
    ex = runtime.executor
    original = (project / "parser.py").read_bytes()
    for i, call in enumerate([
        ToolCall("source", "write", {"path": "parser.py", "content": "x=1"}),
        ToolCall("shell", "bash", {"command": 'python -c "open(\"parser.py\",\"w\")"'}),
        ToolCall("outside", "write", {"path": "../escape.py", "content": "x=1"}),
        ToolCall("commit", "git_commit", {"message": "bypass"}),
    ]):
        result = ex.execute(call)
        assert result.is_error, (i, result)
        assert result.metadata["error_kind"] == "mutation_blocked"
    assert (project / "parser.py").read_bytes() == original
    assert not runtime.context["verify_ledger"].dirty  # denied operations did not execute
    result = ex.execute(ToolCall("test", "write", {
        "path": "tests/test_parser.py", "content": "def test_parse():\n    assert True\n"}))
    assert not result.is_error
    assert (project / "tests/test_parser.py").is_file()


def test_other_project_files_and_cwd_cannot_bypass_scope(project):
    spec = resolve_goal("修复 parser.py 的 bug", cwd=project).spec
    progress = PlanProgress(spec.plan)
    assert tool_guard(spec, progress, ToolCall("a", "write", {"path": "other.py"}))
    assert tool_guard(spec, progress, ToolCall("b", "read", {"path": "x", "cwd": str(project.parent)}))
    assert tool_guard(spec, progress, ToolCall("c", "run_tests", {"paths": "--override-ini=x"}))


def test_plan_runs_steps_and_requires_fresh_real_tests(project):
    spec = resolve_goal("给 parser.py 新增 strict 参数，并补测试", cwd=project).spec
    runtime = _build_agent(project, project)
    runtime.goal.reset(spec.objective, spec)
    ex = runtime.executor
    assert not ex.execute(ToolCall("impl", "edit", {
        "path": "parser.py", "old_text": "def parse(text):", "new_text": "def parse(text, strict=False):"})).is_error
    ex.execute(ToolCall("step1", "complete_task", {"step_id": 0, "artifacts": ["parser.py"]}))
    assert runtime.goal.active and runtime.goal.progress.index == 1
    assert ex.execute(ToolCall("bad", "edit", {"path": "parser.py", "old_text": "strict=False", "new_text": "strict=True"})).is_error
    assert not ex.execute(ToolCall("tests", "write", {
        "path": "tests/test_parser.py",
        "content": "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parents[1]))\nfrom parser import parse\ndef test_strict():\n    assert parse('a b', strict=True) == ['a', 'b']\n"})).is_error
    ex.execute(ToolCall("step2", "complete_task", {"step_id": 1, "artifacts": ["tests/test_parser.py"]}))
    assert runtime.goal.progress.index == 2
    ex.execute(ToolCall("premature", "goal_complete", {}))
    assert runtime.goal.active
    checked = ex.execute(ToolCall("check", "run_tests", {}))
    assert checked.metadata["test_ok"], checked.content
    ex.execute(ToolCall("finish", "goal_complete", {}))
    assert not runtime.goal.active and runtime.goal.outcome == "done"
    assert runtime.goal.progress.completed == [0, 1, 2]


def test_stale_green_is_not_success():
    ledger = VerifyLedger()
    ledger.note_verification(True)
    ledger.note_mutation("edit", {})
    goal = GoalState(text="fix", active=True)
    complete = make_goal_complete_tool(goal, ledger=ledger)
    complete.execute()
    complete.execute()
    assert goal.outcome == "done_unverified"


def test_verified_submission_hint_uses_current_step_and_expires_after_external_edit(project):
    (project / "test_behavior.py").write_text("def test_behavior(): assert True\n", encoding="utf-8")
    spec = resolve_goal("修复 parser.py 中的 bug", cwd=project).spec
    runtime = _build_agent(project, project)
    runtime.goal.reset(spec.objective, spec)

    def call(name, **args):
        return runtime.executor.execute(ToolCall("hint-" + name, name, args))

    assert "next_tool_call" not in call("run_tests").metadata
    call("edit", path="parser.py", old_text="text.split()", new_text="text.strip().split()")
    targeted = call("run_tests", paths="test_behavior.py")
    assert targeted.metadata["test_ok"] and "next_tool_call" not in targeted.metadata
    run = call("run_tests")
    hint = run.metadata["next_tool_call"]
    assert hint == {"name": "complete_task", "arguments": {
        "step_id": 0, "artifacts": ["parser.py"], "require_passing_tests": True}}
    assert json.dumps(hint["arguments"]) in run.content
    assert "step_receipt" not in call("complete_task", step_id=1).metadata
    assert runtime.goal.progress.index == 0
    with (project / "parser.py").open("a", encoding="utf-8") as f:
        f.write("\n# A change after verification.\n")
    stale = call(hint["name"], **hint["arguments"])
    assert "step_receipt" not in stale.metadata and runtime.goal.progress.index == 0
    fresh = call("run_tests").metadata["next_tool_call"]
    assert call(fresh["name"], **fresh["arguments"]).metadata["step_receipt"]["step_id"] == 0
    assert "next_tool_call" not in call("run_tests").metadata


def test_only_real_artifacts_and_a_current_full_suite_complete_a_contract(project):
    from agent.create_agent import ToolCallNode
    from agent.persistence.recovery import checkpoint_state, restore_state, validate_state

    tests = project / "test_behavior.py"
    tests.write_text("def test_behavior():\n    assert True\n", encoding="utf-8")
    spec = resolve_goal("修复 parser.py 中的 bug", cwd=project).spec
    runtime = _build_agent(project, project)
    runtime.goal.reset(spec.objective, spec)
    runtime._contract_identity = contract_id(spec)
    executor = runtime.executor
    receipt = {"step_id": 0, "artifacts": ["parser.py"]}
    assert "No changed artifact" in executor.execute(ToolCall("unmodified", "complete_task", receipt)).content

    original = (project / "parser.py").read_text(encoding="utf-8")
    assert not executor.execute(ToolCall("first-edit", "edit", {
        "path": "parser.py", "old_text": "text.split()", "new_text": "text.strip().split()",
    })).is_error
    assert not executor.execute(ToolCall("undo", "write", {"path": "parser.py", "content": original})).is_error
    assert "No changed artifact" in executor.execute(ToolCall("unchanged-again", "complete_task", receipt)).content
    assert not executor.execute(ToolCall("real-edit", "edit", {
        "path": "parser.py", "old_text": "text.split()", "new_text": "text.strip().split()",
    })).is_error

    saved = json.loads(json.dumps(checkpoint_state(runtime)))
    validate_state(runtime, saved)
    restore_state(runtime, saved)
    assert executor.execute(ToolCall("full", "run_tests", {})).metadata["test_ok"]
    assert not executor.execute(ToolCall("again", "edit", {
        "path": "parser.py", "old_text": "text.strip().split()", "new_text": "text.split(sep=None)",
    })).is_error
    recorded = executor.execute(ToolCall("record", "complete_task", receipt))
    assert recorded.metadata["step_receipt"]["changed_artifacts"] == ["parser.py"]
    stale = executor.execute(ToolCall("finish-stale", "goal_complete", {}))
    assert "full suite" in stale.content and runtime.goal.active

    targeted = executor.execute(ToolCall("targeted", "run_tests", {"paths": "test_behavior.py"}))
    assert targeted.metadata["test_ok"] and targeted.metadata["verify_scope"] == "targeted"
    false_receipt = executor.execute(ToolCall("step-targeted", "complete_task", {"step_id": 1}))
    assert not false_receipt.metadata.get("step_receipt") and runtime.goal.progress.index == 1
    explicit = executor.execute(ToolCall("finish-targeted", "goal_complete", {}))
    assert "full suite" in explicit.content and runtime.goal.active

    node = ToolCallNode(runtime.context)
    assert node.exec({"tool_calls": [
        {"id": "fresh", "function": {"name": "run_tests", "arguments": "{}"}},
    ]})[0] == "goal_done"
    assert runtime.goal.outcome == "done" and runtime.goal.completion["trigger"] == "verified_plan"


def test_full_test_failure_reopens_editing_and_invalidates_receipt(project):
    from agent.create_agent import ToolCallNode

    (project / "test_parser.py").write_text(
        "from parser import parse\n\ndef test_parse():\n    assert parse('a b') == ('a', 'b')\n",
        encoding="utf-8",
    )
    spec = resolve_goal("修复 parser.py 中的 bug", cwd=project).spec
    runtime = _build_agent(project, project)
    runtime.goal.reset(spec.objective, spec)
    ex = runtime.executor
    assert not ex.execute(ToolCall("initial", "edit", {
        "path": "parser.py", "old_text": "text.split()", "new_text": "text.strip().split()",
    })).is_error
    receipt = {"step_id": 0, "artifacts": ["parser.py"]}
    assert ex.execute(ToolCall("first-record", "complete_task", receipt)).metadata["step_receipt"]
    targeted = ex.execute(ToolCall("targeted", "run_tests", {"paths": "test_parser.py"}))
    assert targeted.metadata["test_ok"] is False and runtime.goal.progress.index == 1

    failed = ex.execute(ToolCall("failed", "run_tests", {}))
    assert failed.metadata["test_ok"] is False and failed.metadata["reopened_step"] == 0
    assert runtime.goal.progress.completed == [] and runtime.goal.progress.receipts == {}
    assert not ex.execute(ToolCall("repair", "edit", {
        "path": "parser.py", "old_text": "text.strip().split()", "new_text": "tuple(text.split())",
    })).is_error
    assert ex.execute(ToolCall("second-record", "complete_task", receipt)).metadata["step_receipt"]
    assert ToolCallNode(runtime.context).exec({"tool_calls": [
        {"id": "green", "function": {"name": "run_tests", "arguments": "{}"}},
    ]})[0] == "goal_done"
    assert runtime.goal.outcome == "done"


def test_completion_rejects_test_evidence_after_an_external_edit(project):
    (project / "test_parser.py").write_text(
        "from parser import parse\n\ndef test_parse():\n    assert parse('a b') == ('a', 'b')\n",
        encoding="utf-8",
    )
    spec = resolve_goal("修复 parser.py 中的 bug", cwd=project).spec
    runtime = _build_agent(project, project)
    runtime.goal.reset(spec.objective, spec)
    ex = runtime.executor
    assert not ex.execute(ToolCall("edit", "edit", {
        "path": "parser.py", "old_text": "text.split()", "new_text": "tuple(text.split())",
    })).is_error
    assert ex.execute(ToolCall("record", "complete_task", {
        "step_id": 0, "artifacts": ["parser.py"],
    })).metadata["step_receipt"]
    checked = ex.execute(ToolCall("green", "run_tests", {}))
    assert checked.metadata["test_ok"], checked.content
    (project / "parser.py").write_text("def parse(text):\n    return []\n", encoding="utf-8")
    result = ex.execute(ToolCall("stale", "goal_complete", {}))
    assert "Workspace inputs changed" in result.content and runtime.goal.active
    assert runtime.context["verify_ledger"].dirty


def test_reopening_keeps_earlier_verified_steps_and_artifact_baselines():
    plan = TaskPlan((
        IntentTask("write", "create", workflow="feature"),
        IntentTask("test", "run", workflow="verification", depends_on=(0,)),
        IntentTask("fix", "modify", workflow="bugfix", depends_on=(1,)),
        IntentTask("write", "create", workflow="test_generation", depends_on=(2,)),
        IntentTask("test", "run", workflow="verification", depends_on=(3,)),
    ))
    progress = PlanProgress(plan, [0, 1, 2, 3], {str(i): {} for i in range(4)}, {"test_app.py": None})
    assert progress.reopen_for_failed_verification() == 2
    assert progress.completed == [0, 1] and list(progress.receipts) == ["0", "1"]
    assert progress.artifact_baselines == {"test_app.py": None}


def test_failed_recheck_invalidates_green():
    ledger = VerifyLedger()
    ledger.note_verification(True)
    ledger.note_verification(False)
    assert ledger.dirty and ledger.green_scope == "none"


def test_checkpoint_restores_contract_progress_messages_and_ledger(project, tmp_path):
    spec = resolve_goal("给 parser.py 新增 strict 参数，并补测试", cwd=project).spec
    original = _build_agent(project, project)
    original.goal.reset(spec.objective, spec)
    original.goal.progress.advance()
    original.context["verify_ledger"].note_mutation("edit", {})
    original.conv_mem.add_message({"role": "user", "content": "saved"})
    folder = tmp_path / "checkpoint"
    original.enable_checkpoint(folder)
    original.flow.on_step(7, "chat")
    original._journal.close()
    restored = _build_agent(project, project)
    restored.goal.reset(spec.objective, spec)
    restored.enable_checkpoint(folder)
    assert restored.resumed_step == 7
    assert restored.goal.progress.index == 1
    assert restored.context["verify_ledger"].dirty
    assert restored.conv_mem.messages[-1]["content"] == "saved"
    restored._journal.close()
    other = _build_agent(project, project)
    other.goal.reset("different", replace(spec, objective="different"))
    with pytest.raises(ValueError, match="different task"):
        other.enable_checkpoint(folder)


@pytest.mark.parametrize("data", [[], "bad", {"step": -1}, {"messages_len": "7"}, {"counters": {"tool_calls": -1}}])
def test_invalid_checkpoint_shapes_do_not_crash_or_restore(tmp_path, data):
    from agent.persistence.checkpoint import CheckpointStore
    path = tmp_path / "checkpoint.json"
    if isinstance(data, dict):
        data["version"] = 1
    path.write_text(json.dumps(data), encoding="utf-8")
    assert CheckpointStore(path).load() is None


def test_no_side_effect_if_journal_intent_cannot_be_written():
    from tools.builtins.tool_def import Tool
    executed = []
    ex = ToolExecutor()
    ex.tool_map["change"] = Tool("change", "", {}, lambda: executed.append(True), parallelism="exclusive")
    ex.side_effect_journal = SimpleNamespace(record_intent=lambda *a: False)
    result = ex.execute(ToolCall("write", "change", {}))
    assert result.is_error and executed == []


def test_contracted_batch_keeps_dispatch_order():
    from tools.builtins.tool_def import Tool
    ex = ToolExecutor()
    order = []
    ex.serial_dispatch = lambda: True
    ex.tool_map = {name: Tool(name, "", {}, lambda n=name: order.append(n), parallelism=kind)
                   for name, kind in [("change", "exclusive"), ("check", "safe")]}
    ex.execute_all([ToolCall("a", "change", {}), ToolCall("b", "check", {})])
    assert order == ["change", "check"]


def test_journal_recovers_step_transition_before_next_snapshot(project, tmp_path):
    from agent.persistence.recovery import resume_pending
    spec = resolve_goal("给 parser.py 新增 strict 参数，并补测试", cwd=project).spec
    first = _build_agent(project, project)
    first.goal.reset(spec.objective, spec)
    payload = {"role": "assistant", "content": "", "tool_calls": [
        {"id": "change", "function": {"name": "write", "arguments": {
            "path": "parser.py", "content": "def parse(text, strict=False):\n    return text.split()\n"}}},
        {"id": "next", "function": {"name": "complete_task", "arguments": {"step_id": 0, "artifacts": ["parser.py"]}}},
    ]}
    first.conv_mem.add_message(payload)
    folder = tmp_path / "checkpoint"
    first.enable_checkpoint(folder)
    first.flow.on_step(1, "tool_call")
    for call in first.executor.parse_tool_calls(payload):
        first.executor.execute(call)
    assert first.goal.progress.index == 1
    assert payload["tool_calls"][0]["function"]["arguments"]["path"] == "parser.py"
    first._journal.close()  # simulate crash before ToolCallNode appends replies
    second = _build_agent(project, project)
    second.goal.reset(spec.objective, spec)
    second.enable_checkpoint(folder)
    assert second.goal.progress.index == 1
    resume_pending(second)
    assert second.executor.total_executed == 0
    assert second.executor.replayed == ["change", "next"]
    assert [m["tool_call_id"] for m in second.conv_mem.messages if m["role"] == "tool"] == ["change", "next"]
    conflict = second.executor.execute(ToolCall("change", "write", {"path": "other.py", "content": "bad"}))
    assert conflict.metadata["error_kind"] == "replay_conflict"
    second._journal.close()


def test_newer_checkpoint_is_not_rewound_by_older_journal(project, tmp_path):
    spec = resolve_goal("修复 parser.py 的 bug", cwd=project).spec
    first = _build_agent(project, project)
    first.goal.reset(spec.objective, spec)
    folder = tmp_path / "checkpoint"
    first.enable_checkpoint(folder)
    first.executor.execute(ToolCall("write", "write", {"path": "parser.py", "content": "x=1\n"}))
    first.goal.progress.advance()
    first.flow.on_step(2, "chat")
    first._journal.close()
    second = _build_agent(project, project)
    second.goal.reset(spec.objective, spec)
    second.enable_checkpoint(folder)
    assert second.goal.progress.index == 1
    second._journal.close()


def test_resume_refuses_modified_files_that_no_longer_match(project, tmp_path):
    spec = resolve_goal("修复 parser.py 的 bug", cwd=project).spec
    first = _build_agent(project, project)
    first.goal.reset(spec.objective, spec)
    folder = tmp_path / "checkpoint"
    first.enable_checkpoint(folder)
    first.executor.execute(ToolCall("write", "write", {"path": "parser.py", "content": "x=1\n"}))
    first.flow.on_step(2, "chat")
    first._journal.close()
    (project / "parser.py").write_text("x=2\n", encoding="utf-8")
    second = _build_agent(project, project)
    second.goal.reset(spec.objective, spec)
    with pytest.raises(ValueError, match="file changed"):
        second.enable_checkpoint(folder)


def test_fresh_checkpoint_run_preserves_but_does_not_load_old_state(project, tmp_path):
    runtime = _build_agent(project, project)
    folder = tmp_path / "checkpoint"
    runtime.enable_checkpoint(folder)
    runtime.flow.on_step(9, "chat")
    runtime._journal.close()
    other = _build_agent(project, project)
    other.enable_checkpoint(folder, resume=False)
    assert other.resumed_step == 0 and other.executor.replay_cache == {}
    assert list(folder.glob("checkpoint.json.previous.*"))
    other._journal.close()


def test_run_goal_keeps_restored_ledger_and_cleans_completed_checkpoint(project, tmp_path):
    (project / "test_parser.py").write_text("def test_parser():\n    assert True\n", encoding="utf-8")
    spec = resolve_goal("修复 parser.py 的 bug", cwd=project).spec
    original = _build_agent(project, project)
    original.goal.reset(spec.objective, spec)
    original.goal.progress.advance()
    original.context["verify_ledger"].note_mutation("edit", {})
    folder = tmp_path / "checkpoint"
    original.enable_checkpoint(folder)
    original.flow.on_step(3, "chat")
    original._journal.close()
    restored = _build_agent(project, project)
    restored.goal.reset(spec.objective, spec)
    def execute(_):
        ledger = restored.context["verify_ledger"]
        assert ledger.dirty and restored.goal.progress.index == 1
        checked = restored.executor.execute(ToolCall("fresh", "run_tests", {}))
        assert checked.metadata["test_ok"], checked.content
        restored.executor.execute(ToolCall("complete", "goal_complete", {}))
        return "default", None
    restored.flow.run = execute
    run_goal(restored.flow, restored.goal, runtime=restored, checkpoint_dir=folder)
    assert restored.goal.outcome == "done"
    assert not (folder / "checkpoint.json").exists()


def test_checkpoint_can_resume_after_recording_a_tests_only_delivery(project, tmp_path):
    from agent.goal_resolver import GoalSpec

    plan = TaskPlan((IntentTask("write", "create", workflow="test_generation"),))
    spec = GoalSpec("write the regression test", "write", project, acceptance="none", plan=plan)
    original = _build_agent(project, project)
    original.goal.reset(spec.objective, spec)
    folder = tmp_path / "checkpoint"
    original.enable_checkpoint(folder)
    original.flow.on_step(1, "chat")
    assert not original.executor.execute(ToolCall("write", "write", {
        "path": "test_parser.py", "content": "def test_parser():\n    assert True\n",
    })).is_error
    result = original.executor.execute(ToolCall("record", "complete_task", {
        "step_id": 0, "artifacts": ["test_parser.py"],
    }))
    assert result.metadata["step_receipt"]["changed_artifacts"] == ["test_parser.py"]
    original._journal.close()

    restored = _build_agent(project, project)
    restored.goal.reset(spec.objective, spec)
    restored.enable_checkpoint(folder)
    assert restored.goal.active and restored.goal.progress.current is None
    restored.executor.execute(ToolCall("finish", "goal_complete", {}))
    assert restored.goal.outcome == "done"
    restored._journal.close()


@pytest.mark.parametrize("approved", [True, False])
def test_checkpoint_reopens_a_timed_out_task_only_after_confirmation(project, tmp_path, monkeypatch, approved):
    spec = resolve_goal("修复 parser.py 中的 bug", cwd=project).spec
    runtime = _build_agent(project, project)
    runtime.goal.reset(spec.objective, spec)
    folder = tmp_path / "timeout-checkpoint"
    runtime.enable_checkpoint(folder)
    runtime._journal.record_intent("unknown", "edit", {"path": "parser.py"})
    runtime.goal.recovery_uncertain = True
    runtime.goal.active = False
    runtime.goal.outcome = "blocked"
    runtime.flow.on_step(1, "goal_done")
    runtime._journal.close()

    confirmer = SimpleNamespace(confirm_unknown_tool_state=lambda **kwargs: SimpleNamespace(
        decision="approve" if approved else "deny"))
    monkeypatch.setattr("agent.confirm.get_confirmer", lambda: confirmer)
    restored = _build_agent(project, project)
    restored.goal.reset(spec.objective, spec)
    restored.enable_checkpoint(folder)
    assert restored.goal.active is approved
    assert restored.goal.recovery_uncertain is not approved
    assert restored.goal.outcome == (None if approved else "blocked")
    restored._journal.close()


def test_test_only_step_has_no_implicit_feature_step(project):
    result = resolve_goal("给 parser.py 添加测试", cwd=project)
    assert [t.workflow for t in result.spec.plan.tasks] == ["test_generation", "verification"]


@pytest.mark.parametrize("text", ["修复 parser.py，但不要补测试", "修复 parser.py 不要补测试"])
def test_negated_test_generation_does_not_add_writing_step(project, text):
    result = resolve_goal(text, cwd=project)
    assert [t.workflow for t in result.spec.plan.tasks] == ["bugfix", "verification"]


def test_explicit_no_test_execution_is_enforced(project):
    spec = resolve_goal("给 parser.py 补测试，不要运行测试", cwd=project).spec
    assert spec.acceptance == "none"
    assert [t.workflow for t in spec.plan.tasks] == ["test_generation"]
    assert tool_guard(spec, PlanProgress(spec.plan), ToolCall("check", "run_tests", {}))


def test_real_process_crash_restores_without_repeating_writes(project, tmp_path):
    folder = tmp_path / "checkpoint"
    code = '''
import os, sys
from pathlib import Path
from agent.create_agent import _build_agent
from evals.legacy_goal_fixtures import resolve_goal
root, folder = Path(sys.argv[1]), Path(sys.argv[2])
spec = resolve_goal("修复 parser.py 的 bug", cwd=root).spec
runtime = _build_agent(root, root)
runtime.goal.reset(spec.objective, spec)
payload = {"role":"assistant", "content":"", "tool_calls":[
    {"id":"write", "function":{"name":"write", "arguments":{"path":"parser.py", "content":"answer = 42\\n"}}},
    {"id":"next", "function":{"name":"complete_task", "arguments":{"step_id":0,"artifacts":["parser.py"]}}}]}
runtime.conv_mem.add_message(payload)
runtime.enable_checkpoint(folder)
runtime.flow.on_step(1, "tool_call")
for call in runtime.executor.parse_tool_calls(payload):
    runtime.executor.execute(call)
os._exit(7)
'''
    child = subprocess.run([sys.executable, "-c", code, str(project), str(folder)],
                           cwd=Path(__file__).resolve().parents[2], capture_output=True, timeout=30)
    assert child.returncode == 7, child.stderr.decode(errors="replace")
    runtime = _build_agent(project, project)
    spec = resolve_goal("修复 parser.py 的 bug", cwd=project).spec
    runtime.goal.reset(spec.objective, spec)
    runtime.enable_checkpoint(folder)
    from agent.persistence.recovery import resume_pending
    resume_pending(runtime)
    assert runtime.goal.progress.index == 1
    assert runtime.executor.total_executed == 0
    assert runtime.executor.replayed == ["write", "next"]
    assert runtime.context["verify_ledger"].dirty
    assert (project / "parser.py").read_text() == "answer = 42\n"
    runtime._journal.close()


def test_targeted_python_checks_handle_spaces_without_shell_injection(tmp_path):
    from tools.verification.verify import verify_changes
    path = tmp_path / "test file.py"
    path.write_text("def test_pass():\n    assert True\n", encoding="utf-8")
    report = verify_changes(tmp_path, paths=[path.name])
    assert report.ok and report.ran and not report.tested_nothing, report.summary()


def test_test_path_parser_preserves_windows_paths_and_quoted_spaces():
    from tools.verification.run_tests import _parse_paths
    assert _parse_paths('"tests/test parser.py"') == ["tests/test parser.py"]
    assert _parse_paths(r'C:\repo\test_parser.py') == [r'C:\repo\test_parser.py']
    assert _parse_paths('["tests/test parser.py"]') == ["tests/test parser.py"]


def test_checkpoint_single_writer_lease_releases_on_close(project, tmp_path):
    first = _build_agent(project, project)
    second = _build_agent(project, project)
    folder = tmp_path / "checkpoint"
    first.enable_checkpoint(folder)
    with pytest.raises(ValueError, match="already in use"):
        second.enable_checkpoint(folder)
    first._journal.close()
    second.enable_checkpoint(folder)
    second._journal.close()


def test_missing_tests_description_does_not_disable_validation(project):
    result = resolve_goal("write tests for parser.py, which currently has no tests", cwd=project)
    assert isinstance(result, Goal)
    assert result.spec.acceptance == "tests"


def test_invalid_status_cannot_advance_plan(project):
    spec = resolve_goal("修复 parser.py 的 bug", cwd=project).spec
    goal = GoalState()
    goal.reset(spec.objective, spec)
    tool = make_goal_complete_tool(goal, ledger=VerifyLedger())
    assert "Invalid" in tool.execute(status="surprise")
    assert goal.active and goal.progress.index == 0


@pytest.mark.parametrize("field,value", [("counters", []), ("counters", {"tool_calls": "bad"}), ("verification", [])])
def test_malformed_journal_state_is_rejected_before_restoring(project, field, value):
    from agent.persistence.recovery import validate_state
    runtime = _build_agent(project, project)
    with pytest.raises(ValueError):
        validate_state(runtime, {field: value})


def test_explicit_test_first_request_preserves_step_order(project):
    result = resolve_goal("先给 parser.py 补测试，然后新增 strict 参数", cwd=project)
    assert [t.workflow for t in result.spec.plan.tasks] == ["test_generation", "feature", "verification"]
    assert result.spec.plan.tasks[0].depends_on == ()
    assert result.spec.plan.tasks[1].depends_on == (0,)
