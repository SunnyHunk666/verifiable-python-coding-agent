"""Tests of structured test intent associations and actual pytest execution gates."""
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from agent.contracts import PlanProgress
from agent.create_agent import _build_agent
from agent.goal_resolver import Goal
from intent.taxonomy import TaskPlan
from tools.executor import ToolCall
from web.server import WebSession, resolve_structured_turn


def claim(value, quote=None):
    return {"value": value, "quote": quote or value, "turn": 0}


def operand(file):
    return {**claim(file), "file": ""}


def action(kind, quote, *, targets=(), refs=(), subjects=()):
    return {"kind": claim(kind, quote), "targets": [operand(f) for f in targets],
            "references": [operand(f) for f in refs], "test_subjects": [operand(f) for f in subjects],
            "requirements": [claim(quote)]}


def resolve(root, text, actions):
    data = {"expression": claim("request", text), "deliveries": [], "constraints": [], "unresolved": [], "actions": actions}
    client = Mock()
    client.chat.return_value = {"content": json.dumps(data, ensure_ascii=False)}
    _, goal = resolve_structured_turn(text, root, WebSession(), client_factory=lambda: client)
    assert isinstance(goal, Goal), goal
    return goal.spec


def test_compound_subjects_and_plan_roundtrip(tmp_path):
    for file in ("a.py", "b.py"):
        (tmp_path / file).write_text("value = 1\n")
    text = "修复a.py;给b.py添加功能并做测试;给a.py也生成测试"
    spec = resolve(tmp_path, text, [action("modify", "修复a.py", targets=("a.py",)),
        action("modify", "给b.py添加功能", targets=("b.py",)),
        action("write_tests", "并做测试", subjects=("b.py",)),
        action("write_tests", "给a.py也生成测试", subjects=("a.py",))])
    tasks = spec.plan.tasks
    assert [t.workflow for t in tasks] == ["bugfix", "feature", "discovery", "test_generation", "discovery", "test_generation", "verification"]
    assert tasks[3].test_subjects[0].to_dict() == {"file": "b.py", "symbol": "", "related_steps": [1], "purpose": "feature_behavior"}
    assert tasks[5].test_subjects[0].to_dict() == {"file": "a.py", "symbol": "", "related_steps": [0], "purpose": "regression"}
    assert tasks[2].target_file == "b.py" and tasks[4].target_file == "a.py"
    assert not spec.protected_files
    assert TaskPlan.from_dict(spec.plan.to_dict()).to_dict() == spec.plan.to_dict()
    payload = spec.plan.to_dict()
    payload["tasks"][3]["test_subjects"][0]["related_steps"] = [0]
    with pytest.raises(ValueError, match="association"):
        TaskPlan.from_dict(payload)


def test_reference_is_not_subject_and_multiple_subjects(tmp_path):
    for name in ("a.py", "b.py", "example.py"):
        (tmp_path / name).touch()
    text = "参考 example.py，给 a.py 和 b.py 编写测试"
    spec = resolve(tmp_path, text, [action("write_tests", "给 a.py 和 b.py 编写测试", refs=("example.py",), subjects=("a.py", "b.py"))])
    rows = spec.plan.tasks[1].test_subjects
    assert [(s.file, s.purpose, s.related_steps) for s in rows] == [("a.py", "general", ()), ("b.py", "general", ())]
    assert set(spec.protected_files) == {"a.py", "b.py", "example.py"}


def test_subject_association_respects_symbols_and_unbound_edits():
    from intent.taxonomy import IntentTask, TaskRequirement, related_test_steps, test_purpose
    known = IntentTask("fix", "modify", "a.py", "foo", workflow="bugfix",
                       requirements=(TaskRequirement("fix foo", "fix foo", target_symbol="foo"),))
    unknown = IntentTask("fix", "modify", workflow="bugfix")
    assert related_test_steps([known], "a.py", "foo") == (0,)
    assert related_test_steps([known], "a.py", "bar") == ()
    assert test_purpose([known], "a.py", ()) == "general"
    assert test_purpose([unknown], "a.py", ()) == "unknown"


def runtime_case(tmp_path, monkeypatch, *, existing=False, hidden=False):
    root = tmp_path.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    (root / "a.py").write_text("value = 1\n")
    (root / "test_old.py").write_text("def test_old(): assert True\n")
    name = "test_a.py" if not hidden else "tests/check_a.py"
    (root / name).parent.mkdir(exist_ok=True)
    if existing:
        (root / name).write_text("def test_existing(): assert True\n")
    text = f"给 a.py 编写测试，保存到 {name}"
    spec = resolve(root, text, [action("write_tests", text, targets=(name,), subjects=("a.py",))])
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, spec)
    seq = iter(range(100))
    def call(tool, **args):
        return runtime.executor.execute(ToolCall(str(next(seq)), tool, args))
    return runtime, call, name


@pytest.mark.parametrize("body,hidden,passed", [
    ("from a import value\ndef test_value(): assert value == 1\n", False, True),
    ("import pytest\n@pytest.mark.skip\ndef test_skip(): assert False\n", False, False),
    ("import pytest\n@pytest.mark.xfail\ndef test_xfail(): assert False\n", False, False),
    ("from a import value\ndef test_uncollected(): assert value == 1\n", True, False),
    ("import pytest\n@pytest.mark.parametrize('n', [1, 2])\ndef test_param(n): assert n > 0\n", False, True),
    ("import pytest\n@pytest.mark.parametrize('n', [1, pytest.param(2, marks=pytest.mark.skip)])\ndef test_param(n): assert n > 0\n", False, False),
])
def test_final_gate_observes_generated_nodes(tmp_path, monkeypatch, body, hidden, passed):
    runtime, call, name = runtime_case(tmp_path, monkeypatch, hidden=hidden)
    assert not call("write", path=name, content=body).is_error
    assert call("complete_task", step_id=0, artifacts=[name]).metadata.get("step_receipt")
    state = runtime.goal.progress.to_dict()
    assert PlanProgress.from_dict(runtime.goal.spec.plan, state).to_dict() == state
    result = call("run_tests")
    assert result.metadata["test_ok"], result.content  # unrelated original test passes
    call("goal_complete")
    assert (runtime.goal.outcome == "done") is passed
    if passed:
        assert runtime.goal.completion["verification"]["test_delivery"][0]["status"] == "passed"
    else:
        assert runtime.goal.active and runtime.goal.progress.index == 0
        assert result.metadata.get("reopened_step") == 0


def test_existing_test_file_formatting_is_not_test_delivery(tmp_path, monkeypatch):
    runtime, call, name = runtime_case(tmp_path, monkeypatch, existing=True)
    assert not call("write", path=name, content="# cosmetic\ndef test_existing(): assert True\n").is_error
    assert "No new or changed test function" in call("complete_task", step_id=0, artifacts=[name]).content
    assert runtime.goal.progress.index == 0
    assert not call("write", path=name, content="def test_existing(): assert True\nfrom a import value\ndef test_new(): assert value == 1\n").is_error
    assert call("run_tests").metadata["test_ok"]
    receipt = call("complete_task", step_id=0, artifacts=[name]).metadata["step_receipt"]
    assert receipt["test_nodes"] == {name: ["test_new"]}
    call("goal_complete")
    assert runtime.goal.outcome == "done"


@pytest.mark.parametrize("body", [
    "pass", "...", "return", "return True", "return 1", "assert True", "assert 1 == 1", "assert not False",
    '"""placeholder"""\n    pass', '"""placeholder"""\n    assert True\n    return None',
])
def test_obvious_empty_body_keeps_step_open(tmp_path, monkeypatch, body):
    runtime, call, name = runtime_case(tmp_path, monkeypatch)
    assert not call("write", path=name, content="def test_empty():\n    " + body + "\n").is_error
    result = call("complete_task", step_id=0, artifacts=[name])
    assert not result.metadata.get("step_receipt")
    assert result.metadata["step_rejection"]["code"] == "empty_test_body"
    assert result.metadata["step_rejection"]["functions"] == [name + "::test_empty"]
    assert runtime.goal.active and runtime.goal.progress.index == 0


def test_empty_body_cannot_be_approved_even_after_green_pytest(tmp_path, monkeypatch):
    runtime, call, name = runtime_case(tmp_path, monkeypatch)
    assert not call("write", path=name, content="def test_empty(): return True\n").is_error
    assert call("run_tests").metadata["test_ok"]
    assert call("complete_task", step_id=0, artifacts=[name]).metadata["step_rejection"]["code"] == "empty_test_body"
    rejected = call("goal_complete")
    assert rejected.metadata["completion_gate"]["status"] == "rejected" and runtime.goal.active
    assert not call("write", path=name, content="from a import value\ndef test_behavior(): assert value == 1\n").is_error
    assert call("complete_task", step_id=0, artifacts=[name]).metadata.get("step_receipt")
    assert call("run_tests").metadata["test_ok"]
    assert call("goal_complete").metadata["completion_gate"]["status"] == "approved"


def test_plain_pytest_class_empty_method_is_rejected(tmp_path, monkeypatch):
    runtime, call, name = runtime_case(tmp_path, monkeypatch)
    assert not call("write", path=name, content="class TestPlain:\n    def test_empty(self): pass\n").is_error
    result = call("complete_task", step_id=0, artifacts=[name])
    assert result.metadata["step_rejection"]["functions"] == [name + "::TestPlain::test_empty"]


def test_autouse_conftest_behavior_is_not_rejected(tmp_path, monkeypatch):
    runtime, call, name = runtime_case(tmp_path, monkeypatch)
    (tmp_path / "conftest.py").write_text("import pytest\nfrom a import value\n@pytest.fixture(autouse=True)\ndef check_value(): assert value == 1\n")
    assert not call("write", path=name, content="def test_fixture(): pass\n").is_error
    assert call("complete_task", step_id=0, artifacts=[name]).metadata.get("step_receipt")
    assert call("run_tests").metadata["test_ok"]
    call("goal_complete")
    assert runtime.goal.outcome == "done"


@pytest.mark.parametrize("body", [
    "from a import value\ndef test_no_exception(): int(value)\n",
    "import pytest\nfrom a import value\n@pytest.fixture\ndef checked(): assert value == 1\ndef test_fixture(checked): pass\n",
    "import pytest\nfrom a import value\n@pytest.fixture\ndef checked(): assert value == 1\n@pytest.mark.usefixtures('checked')\ndef test_fixture(): pass\n",
    "from a import value\nclass TestFixture:\n    def setup_method(self): assert value == 1\n    def test_fixture(self): pass\n",
    "import pytest\nfrom a import value\n@pytest.fixture(autouse=True)\ndef checked(): assert value == 1\ndef test_fixture(): pass\n",
])
def test_real_no_assert_or_fixture_checks_are_not_rejected(tmp_path, monkeypatch, body):
    runtime, call, name = runtime_case(tmp_path, monkeypatch)
    assert not call("write", path=name, content=body).is_error
    assert call("complete_task", step_id=0, artifacts=[name]).metadata.get("step_receipt")
    assert call("run_tests").metadata["test_ok"]
    call("goal_complete")
    assert runtime.goal.outcome == "done"


def test_old_receipt_with_empty_body_is_rejected_at_final_gate(tmp_path, monkeypatch):
    import hashlib
    runtime, call, name = runtime_case(tmp_path, monkeypatch)
    assert not call("write", path=name, content="def test_empty(): assert True\n").is_error
    progress = runtime.goal.progress
    # Simulate a receipt persisted before the narrow static policy existed.
    progress.receipts["0"] = {"step_id": 0, "workflow": "test_generation", "artifacts": {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()}, "changed_artifacts": [name],
        "test_nodes": {name: ["test_empty"]}}
    progress.advance()
    result = call("run_tests")
    assert result.metadata["test_ok"] and result.metadata["reopened_step"] == 0
    assert result.metadata["test_delivery"][0]["files"][0]["functions"][0]["status"] == "empty_body"
    assert runtime.goal.active


def test_cannot_omit_a_changed_test_artifact(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    (root / "a.py").write_text("value = 1\n")
    spec = resolve_structured_turn("给 a.py 写一个测试用例", root, WebSession(),
                                   client_factory=lambda: pytest.fail("Expected a rule-only interpretation"))[1].spec
    runtime = _build_agent(root, root)
    runtime.goal.reset(spec.objective, spec)
    seq = iter(range(20))
    def call(tool, **args):
        return runtime.executor.execute(ToolCall(str(next(seq)), tool, args))
    call("read", path="a.py")
    names = ["test_a.py", "test_extra.py"]
    assert call("complete_task", step_id=0, write_paths=names, evidence="Read subject.").metadata.get("step_receipt")
    for name in names:
        assert not call("write", path=name, content="from a import value\ndef test_value(): assert value == 1\n").is_error
    rejection = call("complete_task", step_id=1, artifacts=[names[0]])
    assert "List all changed test artifacts" in rejection.content and names[1] in rejection.content
    assert call("complete_task", step_id=1, artifacts=names).metadata.get("step_receipt")


def test_compound_reopens_test_suffix_without_rewriting_implementation(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    for name in ("a.py", "b.py"):
        (root / name).write_text("value = 1\n")
    text = "修复a.py;给b.py添加功能并做测试;给a.py也生成测试"
    spec = resolve(root, text, [action("modify", "修复a.py", targets=("a.py",)),
        action("modify", "给b.py添加功能", targets=("b.py",)),
        action("write_tests", "并做测试", subjects=("b.py",)),
        action("write_tests", "给a.py也生成测试", subjects=("a.py",))])
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, spec)
    seq = iter(range(100))
    def call(tool, **args):
        return runtime.executor.execute(ToolCall(str(next(seq)), tool, args))
    def submit(step, file):
        assert call("complete_task", step_id=step, artifacts=[file]).metadata.get("step_receipt")
    def discover(step, subject, name):
        assert not call("read", path=subject).is_error
        assert call("complete_task", step_id=step, write_paths=[name], evidence="Read named subject.").metadata.get("step_receipt")
    for i, name in enumerate(("a.py", "b.py")):
        assert not call("write", path=name, content="value = 2\n").is_error
        submit(i, name)
    discover(2, "b.py", "test_b.py")
    assert not call("write", path="test_b.py", content="import pytest\n@pytest.mark.skip\ndef test_b(): assert False\n").is_error
    submit(3, "test_b.py")
    discover(4, "a.py", "test_a.py")
    assert not call("write", path="test_a.py", content="from a import value\nfrom b import value as other\ndef test_a(): assert value == 2\ndef test_other_unchanged(): assert other == 2\n").is_error
    submit(5, "test_a.py")
    result = call("run_tests")
    assert result.metadata["test_ok"] and result.metadata["reopened_step"] == 3
    progress = runtime.goal.progress
    assert progress.completed == [0, 1, 2]
    assert PlanProgress.from_dict(spec.plan, progress.to_dict()).reopened_test_paths == progress.reopened_test_paths
    assert call("write", path="a.py", content="value = 9\n").is_error
    assert not call("write", path="test_b.py", content="from b import value\nfrom a import value as other\ndef test_b(): assert value == 2\ndef test_other_unchanged(): assert other == 2\n").is_error
    submit(3, "test_b.py")
    discover(4, "a.py", "test_a.py")
    submit(5, "test_a.py")
    # A later pair may exhaust the shared timeout budget. Preserve the
    # already verified first group, then resume the remaining group.
    from agent.verification import structured_pairs
    compare = structured_pairs._compare_group
    with monkeypatch.context() as patch:
        def transient_failure(source, temp, step, *args):
            if step == 5:
                raise ValueError("Insufficient remaining time to start a closeout command")
            return compare(source, temp, step, *args)
        patch.setattr(structured_pairs, "_compare_group", transient_failure)
        partial = call("run_tests")
        assert [r["verdict"] for r in partial.metadata["structured_pairs"]] == ["distinguishes_change", "unusable_execution"]
        assert runtime.goal.progress.index == 6
        assert runtime.goal.active
    final = call("run_tests")
    assert final.metadata["test_ok"] and final.metadata["structured_pair_reused_steps"] == [3]
    call("goal_complete")
    assert runtime.goal.outcome == "done"
    assert (root / "a.py").read_text() == (root / "b.py").read_text() == "value = 2\n"
    assert [r["status"] for r in runtime.goal.completion["verification"]["test_delivery"]] == ["passed", "passed"]
    pairs = runtime.goal.completion["verification"]["structured_pairs"]
    assert [(p["step_id"], p["related_steps"], p["reverted_files"], p["verdict"]) for p in pairs] == [
        (3, [1], ["b.py"], "distinguishes_change"), (5, [0], ["a.py"], "distinguishes_change")]
    for pair, file in zip(pairs, ("test_b.py", "test_a.py")):
        assert pair["base"]["nodes"][file + "::test_other_unchanged"]["phases"]["call"]["outcome"] == "passed"
