"""Web reading, scoped handoff and durable step receipts for unspecified file paths."""
from dataclasses import replace

import pytest

from agent.create_agent import _build_agent
from agent.contracts import PlanProgress
from agent.goal_resolver import Chat, Clarify, Goal
from agent.planning.interpretation_router import resolve_interpretation
from evals.web_intent_acceptance import score
from intent.interpretation import Action, Claim, Interpretation, Operand, Reading
from tools.executor import ToolCall
from web.server import WebSession, _decision_payload, resolve_structured_turn


def turn(text, root, session=None):
    def no_model():
        pytest.fail("This literal request should resolve offline")
    return resolve_structured_turn(text, root, session or WebSession(), client_factory=no_model)[1]


@pytest.mark.parametrize("text", ["项目运行不了。", "帮我看看为什么运行不了，先别改。"])
def test_project_failure_is_readonly(tmp_path, text):
    result = turn(text, tmp_path)
    assert isinstance(result, Chat) and result.reason == "workspace_findings"


def test_unspecified_test_delivery_defaults_to_workspace(tmp_path):
    request = "帮我给xxx.py写一个测试用例"
    goal = turn(request, tmp_path)
    assert isinstance(goal, Goal) and request in goal.spec.objective
    assert goal.spec.plan.tasks[0].target_file == "xxx.py" and goal.spec.write_scope == ()
    chat = turn(request + "，只发在聊天框里。", tmp_path)
    assert isinstance(chat, Chat) and chat.reason == "chat_code"


@pytest.mark.parametrize("prefix", ["", "/goal ", "/goal\n"])
def test_cli_launches_the_structured_goal(tmp_path, monkeypatch, prefix):
    from types import SimpleNamespace

    from agent import cli, create_agent
    from agent.routing import structured_turn
    from core import llm_client
    from telemetry import decision_log

    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.py").touch()
    requests = iter((prefix + "请修复 a.py", "exit"))
    monkeypatch.setattr(cli, "_read_chat_input", lambda: next(requests))
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    monkeypatch.setattr(cli, "_finalize_session", lambda *args: None)
    monkeypatch.setattr(llm_client, "get_client", lambda: SimpleNamespace(token_summary=lambda: ""))
    monkeypatch.setattr(decision_log, "JsonlRecorder", lambda path: decision_log.NullRecorder())
    monkeypatch.setattr(structured_turn, "semantic_client", lambda: pytest.fail("literal request should use rules"))
    launched = []
    monkeypatch.setattr(cli, "_run_goal_interactive",
                        lambda runtime, objective, spec, session: launched.append(spec))

    create_agent.run_chat()

    spec, = launched
    assert spec.source == "web_structured"
    assert spec.write_scope == ("a.py",)
    assert spec.plan.tasks[0].workflow == "bugfix"


def test_structured_turn_only_binds_a_confirmed_last_changed_file(tmp_path):
    (tmp_path / "a.py").touch()
    (tmp_path / "b.py").touch()
    request = "继续修改上次改动的文件。"
    session = WebSession(changed_files=("a.py", "b.py"))
    assert isinstance(turn(request, tmp_path, session), Clarify)
    session.changed_files = ("a.py",)
    assert turn(request, tmp_path, session).spec.write_scope == ("a.py",)
    session.changed_files_partial = True
    assert isinstance(turn(request, tmp_path, session), Clarify)


@pytest.mark.parametrize("tests_only", [False, True])
def test_discovery_dispatch_and_resume(tmp_path, monkeypatch, tests_only):
    root = tmp_path.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    for name in ("xxx.py", "reference.py", "other.py"):
        (root / name).write_text("value = 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests/test_existing.py").write_text("def test_old(): assert True\n", encoding="utf-8")
    objective = "给 xxx.py 补一个回归测试。" if tests_only else "修复项目的数值解析问题。"
    if tests_only:
        spec = turn(objective, root).spec
    else:
        # Startup requests now require a registered script profile; this
        # generic pathless repair exercises the original static discovery scope.
        reading = Reading(Claim("request", objective), actions=(Action(Claim("modify", objective)),))
        spec = resolve_interpretation(objective, Interpretation("model", reading), root).spec
    assert spec.read_scope == (".",) and spec.write_scope == ()
    assert [t.workflow for t in spec.plan.tasks] == ["discovery", "test_generation" if tests_only else "bugfix", "verification"]
    spec = replace(spec, protected_files=(*spec.protected_files, "reference.py"))
    runtime = _build_agent(root, root)
    runtime.goal.reset(objective, spec)
    sequence = iter(range(80))
    def call(name, **kwargs):
        return runtime.executor.execute(ToolCall(str(next(sequence)), name, kwargs))
    def bind(*paths):
        return call("complete_task", step_id=0, write_paths=list(paths), evidence="Read subject and inspected layout.")
    selected = "tests/test_new.py" if tests_only else "xxx.py"
    assert call("write", path=selected, content="bad").is_error
    assert call("run_tests").is_error and call("scratch_check", code="pass").is_error
    assert not bind(selected).metadata.get("step_receipt")
    for name in ("xxx.py", "reference.py", "tests/test_existing.py"):
        assert not call("read", path=name).is_error
    for bad in ("../escape.py", ".git/tool.py", "reference.py", "tests/test_existing.py", "setup.py",
                "xxx.py" if tests_only else "other.py"):
        assert not bind(selected, bad).metadata.get("step_receipt")
        assert runtime.goal.progress.index == 0
    registered = bind(selected)
    assert registered.metadata["step_receipt"]["write_paths"] == [selected]
    folder = root / ".checkpoints"
    runtime.enable_checkpoint(folder)
    runtime.flow.on_step(3, "chat")
    runtime._journal.close()
    runtime = _build_agent(root, root)
    runtime.goal.reset(objective, spec)
    runtime.enable_checkpoint(folder)
    assert runtime.resumed_step == 3 and runtime.goal.progress.index == 1
    assert call("write", path="other.py", content="bad").is_error
    if tests_only:
        assert call("write", path="xxx.py", content="bad").is_error
        assert call("write", path=selected + "/another.py", content="bad").is_error
        (root / selected).write_text("# another writer", encoding="utf-8")
        assert call("write", path=selected, content="bad").is_error
        (root / selected).unlink()
    body = "from xxx import value\ndef test_new():\n    assert value == 1\n" if tests_only else "value = 2\n"
    assert not call("write", path=selected, content=body).is_error
    assert call("complete_task", step_id=1, artifacts=[selected]).metadata.get("step_receipt")
    assert (root / "other.py").read_text() == "value = 1\n"
    runtime._journal.close()


def test_new_module_defaults_to_a_checked_project_location(tmp_path):
    root = tmp_path.resolve()
    (root / "src").mkdir()
    (root / "src/existing.py").touch()
    text = "写一个把秒数转换为分钟的 Python 模块。"
    reading = Reading(Claim("request", text), actions=(Action(Claim("create", "写一个")),))
    goal = resolve_interpretation(text, Interpretation("model", reading), root)
    assert isinstance(goal, Goal) and not reading.deliveries and goal.spec.write_scope == ()
    rt = _build_agent(root, root)
    rt.goal.reset(text, goal.spec)
    seq = iter(range(20))
    def call(tool, **args):
        return rt.executor.execute(ToolCall(str(next(seq)), tool, args))
    def bind(path):
        return call("complete_task", step_id=0, write_paths=[path], evidence="implementation package")
    selected = "src/duration.py"
    assert not bind(selected).metadata.get("step_receipt")
    assert not call("ls", path="src").is_error
    assert not bind("src/existing.py").metadata.get("step_receipt")
    assert not bind("../duration.py").metadata.get("step_receipt")
    assert bind(selected).metadata["step_receipt"]["write_paths"] == [selected]
    rt.goal.progress = PlanProgress.from_dict(goal.spec.plan, rt.goal.progress.to_dict())
    assert call("write", path="src/existing.py", content="bad").is_error
    assert not call("write", path=selected, content="def minutes(seconds):\n    return seconds / 60\n").is_error
    assert (root / selected).is_file()


def test_pathless_csv_repair_resolves_target_gap_without_granting_a_write(tmp_path):
    text = "修复 CSV 导出时名字带逗号会多出一列的问题。"
    reading = Reading(Claim("request", text), (Claim("workspace_change", "修复"),),
                      (Action(Claim("modify", "修复")),), unresolved=("target",))
    result = resolve_interpretation(text, Interpretation("model", reading), tmp_path)
    assert isinstance(result, Goal) and result.spec.write_scope == ()
    assert [t.workflow for t in result.spec.plan.tasks][:2] == ["discovery", "bugfix"]
    uncertain = replace(reading, unresolved=("condition", "target"))
    assert isinstance(resolve_interpretation(text, Interpretation("model", uncertain), tmp_path), Clarify)


def test_compound_contract_grader_requires_deferred_test(tmp_path):
    text = "参考 normal.py 的实现修复 reader.py，再给改动补回归测试。normal.py 别动。"
    (tmp_path / "reader.py").touch()
    actions = (Action(Claim("modify", "修复"), (Operand("reader.py", "reader.py"),),
                      (Operand("normal.py", "normal.py"),)), Action(Claim("write_tests", "补回归测试")))
    reading = Reading(Claim("request", text), (Claim("workspace_change", text),), actions, unresolved=("target",))
    goal = resolve_interpretation(text, Interpretation("model", reading), tmp_path)
    assert isinstance(goal, Goal) and goal.spec.protected_files == ("normal.py",)
    case = {"expected": {"route": "workspace_change", "targets": ["reader.py"], "references": ["normal.py"],
                         "deliveries": ["workspace_change"], "discover_workflows": ["test_generation"]}}
    response = {"decision": _decision_payload(goal),
                "interpretation": {"reading": {"deliveries": [{"value": "workspace_change"}]}}}
    assert not score(case, [response], tmp_path)["errors"]
    response["decision"]["spec"]["plan"]["tasks"].pop(1)
    assert "wrong_discovery_plan" in score(case, [response], tmp_path)["errors"]


def test_missing_antecedent_cannot_be_discovered_from_a_comparison_file(tmp_path):
    text = "Make it behave like normal.py."
    reading = Reading(Claim("request", text), (Claim("workspace_change", text),),
                      (Action(Claim("modify", text), references=(Operand("normal.py", "normal.py"),)),),
                      unresolved=("target",))
    assert isinstance(resolve_interpretation(text, Interpretation("model", reading), tmp_path), Clarify)


@pytest.mark.parametrize("test_clause,expected_goal", [
    ("再给改动补回归测试", True), ("再给改动补回归测试，写到 reader.py", False),
    ("再给改动补回归测试，写到 tests/test_other.py", False)])
def test_repeat_of_prior_edit_target_is_not_a_test_destination(tmp_path, test_clause, expected_goal):
    (tmp_path / "reader.py").touch()
    text = f"参考 normal.py 的实现修复 reader.py，{test_clause}。normal.py 别动。"
    target = Operand("reader.py", "reader.py")
    actions = (Action(Claim("modify", "修复 reader.py"), (target,), (Operand("normal.py", "normal.py"),)),
               Action(Claim("write_tests", "再给改动补回归测试"), (target,)))
    reading = Reading(Claim("request", text), (Claim("workspace_change", text),), actions)
    decision = resolve_interpretation(text, Interpretation("model", reading), tmp_path)
    if expected_goal:
        assert isinstance(decision, Goal) and decision.spec.write_scope == ("reader.py",)
        assert [t.workflow for t in decision.spec.plan.tasks] == ["bugfix", "discovery", "test_generation", "verification"]
        assert decision.spec.protected_files == ("normal.py",)
    else:
        assert isinstance(decision, Clarify)


def _repair_reading(text):
    # Simulate a valid but incomplete model reading: no constraint extracted.
    return Interpretation("model", Reading(Claim("request", text), actions=(
        Action(Claim("modify", "修复 a.py"), (Operand("a.py", "a.py"),)),)))


def test_unmatched_rule_does_not_prevent_planning_a_clear_repair(tmp_path, monkeypatch):
    from evals import legacy_direct_plan as direct_plan
    text = "修复 a.py，让解析函数支持空行"
    (tmp_path / "a.py").touch()
    assert direct_plan._rules(text)[0] is None
    monkeypatch.setattr(direct_plan, "_rules", lambda *a: pytest.fail("legacy planner must not run"))
    goal = resolve_interpretation(text, _repair_reading(text), tmp_path)
    assert isinstance(goal, Goal) and goal.spec.write_scope == ("a.py",)


@pytest.mark.parametrize("tail,reason", [
    ("然后等我确认再提交", "approval_boundary"),
    ("然后等我确认后再修改文件", "approval_boundary"),
    ("如果测试失败就修复代码，如果通过就新增功能", "conditional_workflow"),
])
def test_uncompiled_workflow_condition_is_not_silently_dropped(tmp_path, tail, reason):
    (tmp_path / "a.py").touch()
    text = "修复 a.py 的解析错误，" + tail
    decision = resolve_interpretation(text, _repair_reading(text), tmp_path)
    assert isinstance(decision, Clarify) and decision.reason == reason


@pytest.mark.parametrize("tail", [
    "等我确认后执行 Git commit", "先不要 Git commit",
    "wait for my approval before git commit",
])
def test_explicit_git_limit_is_compiled_from_original_input(tmp_path, tail):
    (tmp_path / "a.py").touch()
    text = "修复 a.py 的解析错误，" + tail
    goal = resolve_interpretation(text, _repair_reading(text), tmp_path)
    assert isinstance(goal, Goal) and goal.spec.commit_policy == "manual"


def test_manual_commit_contract_survives_actual_completion(tmp_path, monkeypatch):
    import os
    import sys
    from pathlib import Path
    from agent.contracts import contract_id
    from agent.runtime import goal_completion

    root = tmp_path.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "1")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(goal_completion, "commit_task_artifacts",
                        lambda *a, **kw: pytest.fail("manual approval must stop automatic Git commit"))
    (root / "a.py").write_text("def parse(text): return text\n", encoding="utf-8")
    (root / "test_a.py").write_text("from a import parse\n\ndef test_parse():\n    assert parse(' x ') == 'x'\n",
                                     encoding="utf-8")
    text = "修复 a.py 的解析错误，然后等我确认后再执行 Git commit"
    goal = resolve_interpretation(text, _repair_reading(text), root)
    assert isinstance(goal, Goal) and goal.spec.commit_policy == "manual"
    assert _decision_payload(goal)["spec"]["commit_policy"] == "manual"
    assert contract_id(goal.spec) != contract_id(replace(goal.spec, commit_policy="default"))
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, goal.spec)
    sequence = iter(range(20))
    def call(name, **arguments):
        return runtime.executor.execute(ToolCall(str(next(sequence)), name, arguments))
    assert call("git_commit", message="premature").is_error
    assert call("bash", command="git commit -m premature").is_error
    assert not call("write", path="a.py", content="def parse(text): return text.strip()\n").is_error
    assert call("complete_task", step_id=0, artifacts=["a.py"]).metadata.get("step_receipt")
    assert call("run_tests").metadata["test_ok"]
    result = call("goal_complete")
    assert runtime.goal.outcome == "done"
    assert result.metadata["commit_pending_approval"] and not result.metadata["committed"]
    assert "Git 提交等待用户另行确认" in runtime.goal.completion["text"]


def _normalize_actions():
    return (
        Action(Claim("modify", "去除首尾空格"), (Operand("normalize", "a.py 中的 normalize", file="a.py"),),
               requirements=(Claim("去除首尾空格", "去除首尾空格"),)),
        Action(Claim("modify", "统一转小写"), (Operand("normalize", "a.py 中的 normalize", file="a.py"),),
               requirements=(Claim("统一转小写", "统一转小写"),)),
    )


@pytest.mark.parametrize("body,expected", [
    ("return name.strip().lower()", True),
    ("return name.strip()", False),
    ("return name.lower()", False),
    ("return name  # TODO", False),
])
def test_same_file_two_requirements_complete_in_one_edit(tmp_path, monkeypatch, body, expected):
    import os
    import sys
    from pathlib import Path
    from agent.contracts import contract_id
    from agent.create_agent import goal_message
    from agent.persistence.recovery import checkpoint_state, restore_state, validate_state
    from intent.taxonomy import TaskPlan
    import json

    root = tmp_path.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    (root / "a.py").write_text("def normalize(name): return name\n", encoding="utf-8")
    (root / "test_a.py").write_text(
        "from a import normalize\n\ndef test_spaces():\n    assert normalize(' x ') == 'x'\n"
        "def test_lower():\n    assert normalize('X') == 'x'\n"
        "def test_combination():\n    assert normalize(' X ') == 'x'\n", encoding="utf-8")
    text = "修改 a.py 中的 normalize，让它去除首尾空格并统一转小写。"
    reading = Reading(Claim("request", text), actions=_normalize_actions())
    goal = resolve_interpretation(text, Interpretation("model", reading), root)
    assert isinstance(goal, Goal)
    spec = goal.spec
    implementation, verification = spec.plan.tasks
    assert implementation.target_file == "a.py" and implementation.target_symbol == "normalize"
    assert [r.value for r in implementation.requirements] == ["去除首尾空格", "统一转小写"]
    assert verification.depends_on == (0,) and spec.write_scope == ("a.py",)
    serialized = spec.plan.to_dict()
    assert TaskPlan.from_dict(serialized).tasks == spec.plan.tasks
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, spec)
    runtime._contract_identity = contract_id(spec)
    assert all(r.value in goal_message(runtime.goal)["content"] for r in implementation.requirements)
    sequence = iter(range(20))
    def call(name, **arguments):
        return runtime.executor.execute(ToolCall(str(next(sequence)), name, arguments))
    assert not call("write", path="a.py", content=f"def normalize(name): {body}\n").is_error
    assert call("complete_task", step_id=0, artifacts=["a.py"]).metadata.get("step_receipt")
    assert runtime.goal.progress.index == 1
    snapshot = json.loads(json.dumps(checkpoint_state(runtime)))
    validate_state(runtime, snapshot)
    restore_state(runtime, snapshot)
    assert runtime.goal.progress.plan.tasks[0].requirements == implementation.requirements
    assert call("run_tests").metadata["test_ok"] is expected
    call("goal_complete")
    if expected:
        assert runtime.goal.outcome == "done"
    else:
        assert runtime.goal.active and runtime.goal.progress.index == 0


@pytest.mark.parametrize("barrier", ["different_file", "verification", "separate_submission", "different_symbol"])
def test_merge_preserves_file_scope_order_and_individual_symbols(tmp_path, barrier):
    (tmp_path / "a.py").touch()
    (tmp_path / "b.py").touch()
    text = "修改 a.py 中的 normalize，让它去除首尾空格并统一转小写。"
    first, second = _normalize_actions()
    actions = (first, second)
    if barrier == "different_file":
        second = replace(second, targets=(Operand("normalize", "b.py 中的 normalize", file="b.py"),))
        text += " 第二项修改在 b.py。"
        actions = (first, second)
    elif barrier == "verification":
        text += " 中间执行测试。"
        actions = (first, Action(Claim("run_tests", "执行测试")), second)
    elif barrier == "separate_submission":
        text += " 两项分别提交。"
    else:
        second = replace(second, targets=(Operand("lower_name", "a.py 中的 lower_name", file="a.py"),))
        text += " 第二项修改 lower_name。"
        actions = (first, second)
    reading = Reading(Claim("request", text), actions=actions)
    goal = resolve_interpretation(text, Interpretation("model", reading), tmp_path)
    assert isinstance(goal, Goal)
    tasks = goal.spec.plan.tasks
    writes = [task for task in tasks if task.mutating]
    if barrier == "different_symbol":
        assert len(writes) == 1 and not writes[0].target_symbol
        assert [r.target_symbol for r in writes[0].requirements] == ["normalize", "lower_name"]
    else:
        assert len(writes) == 2
    if barrier == "verification":
        assert tasks[1].workflow == "verification" and tasks[2].depends_on == (1,)
    if barrier == "different_file":
        assert [task.target_file for task in writes] == ["a.py", "b.py"]


def test_react_model_context_refreshes_requirements_after_step_change(tmp_path, monkeypatch):
    from agent import create_agent

    root = tmp_path.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    (root / "a.py").touch()
    (root / "b.py").touch()
    first, second = _normalize_actions()
    second = replace(second, targets=(Operand("b.py", "b.py"),))
    text = "修改 a.py，去除首尾空格；再修改 b.py，统一转小写。"
    reading = Reading(Claim("request", text), actions=(first, second))
    decision = resolve_interpretation(text, Interpretation("model", reading), root)
    assert isinstance(decision, Goal)
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, decision.spec)
    runtime.conv_mem.add_message(create_agent.goal_message(runtime.goal))
    requests = []

    def reply(**kwargs):
        requests.append(kwargs["messages"][-1]["content"])
        return {"role": "assistant", "content": "ok"}

    monkeypatch.setattr("agent.runtime.chat_node.call_llm", reply)
    node = create_agent.ChatNode(context=runtime.context)
    node.exec(None)
    assert "step 0" in requests[-1] and "去除首尾空格" in requests[-1]
    assert "统一转小写" not in requests[-1]
    runtime.executor.execute(ToolCall("write", "write", {"path": "a.py", "content": "value = 1\n"}))
    assert runtime.executor.execute(ToolCall("step", "complete_task", {
        "step_id": 0, "artifacts": ["a.py"]})).metadata.get("step_receipt")
    node.exec(None)
    assert "step 1" in requests[-1] and "b.py" in requests[-1] and "统一转小写" in requests[-1]
    assert "去除首尾空格" not in requests[-1]
