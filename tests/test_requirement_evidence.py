"""Runtime evidence must be tied to registered tests and the current workspace."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from agent.verification.completion_summary import completion_report
from agent.contracts import contract_id
from agent.create_agent import _build_agent
from agent.goal_resolver import Goal
from agent.verification.requirement_evidence import bind_requirement_checks, requirement_evidence
from tools.executor import ToolCall
from web.server import WebSession, resolve_structured_turn


def declaration(requirement, nodeid, **fields):
    return {"target_file": "reader.py", "target_symbol": "normalize", "requirement": requirement,
            "nodeid": nodeid, **fields}


def make_case(root, monkeypatch, *, skipped=False, missing=False, bind=True, reverse=False):
    root = root.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    (root / "reader.py").write_text("def normalize(name): return name\n", encoding="utf-8")
    (root / "tests").mkdir()
    test_file = root / "tests/test_reader.py"
    test_file.write_text(
        "import pytest\nfrom reader import normalize\n\n"
        "def test_strip():\n    assert normalize(' alice ') == 'alice'\n\n"
        + ("@pytest.mark.skip(reason='not executed')\n" if skipped else "")
        + "def test_lower():\n    assert normalize('ALICE') == 'alice'\n",
        encoding="utf-8")
    text = "修改 reader.py 中的 normalize，去除首尾空格并统一转小写。"

    def claim(value, quote):
        return {"value": value, "quote": quote, "turn": 0}

    data = {"expression": claim("request", text), "deliveries": [], "constraints": [], "unresolved": [],
            "actions": [{"kind": claim("modify", text),
                         "targets": [{**claim("normalize", "reader.py 中的 normalize"), "file": "reader.py"}],
                         "references": [], "requirements": [claim("去除首尾空格", "去除首尾空格"),
                                                            claim("统一转小写", "统一转小写")]}]}
    client = Mock()
    client.chat.return_value = {"content": json.dumps(data, ensure_ascii=False)}
    if reverse:
        data["actions"][0]["requirements"].reverse()
        client.chat.return_value = {"content": json.dumps(data, ensure_ascii=False)}
    declarations = (declaration("去除首尾空格", "tests/test_reader.py::test_strip"),
                    declaration("统一转小写", "tests/test_reader.py::test_missing" if missing else "tests/test_reader.py::test_lower"))
    _, goal = resolve_structured_turn(text, root, WebSession(), client_factory=lambda: client,
                                       requirement_checks=declarations if bind else ())
    assert isinstance(goal, Goal)
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, goal.spec)
    sequence = iter(range(100))

    def call(tool, **args):
        return runtime.executor.execute(ToolCall(str(next(sequence)), tool, args))

    return runtime, call, test_file


def submit(call, body):
    assert not call("write", path="reader.py", content=f"def normalize(name): {body}\n").is_error
    assert call("complete_task", step_id=0, artifacts=["reader.py"]).metadata.get("step_receipt")


@pytest.mark.parametrize("body,skipped,missing,wanted", [
    ("return name.strip().lower()", False, False, ("passed", "passed")),
    ("return name.strip()", False, False, ("passed", "failed")),
    ("return name.lower()", False, False, ("failed", "passed")),
    ("return name  # comment", False, False, ("failed", "failed")),
    ("return name.strip().lower()", True, False, ("passed", "unverified")),
    ("return name.strip().lower()", False, True, ("passed", "unverified")),
])
def test_registered_requirement_checks_control_real_completion(tmp_path, monkeypatch, body, skipped, missing, wanted):
    runtime, call, test_file = make_case(tmp_path, monkeypatch, skipped=skipped, missing=missing)
    spec = runtime.goal.spec
    assert "tests/test_reader.py" in spec.protected_files and "tests/test_reader.py" in spec.read_scope
    assert contract_id(spec) != contract_id(replace(spec, requirement_checks=()))
    original = test_file.read_bytes()
    assert call("write", path="tests/test_reader.py", content="def test_fake(): assert True").is_error
    assert test_file.read_bytes() == original
    submit(call, body)
    run = call("run_tests")
    evidence = requirement_evidence(runtime.goal, runtime.context["verify_ledger"])
    assert tuple(r["status"] for r in evidence) == wanted
    assert tuple(r["status"] for r in run.metadata["requirement_evidence"]) == wanted
    call("goal_complete")
    if wanted == ("passed", "passed"):
        assert runtime.goal.outcome == "done"
        report = runtime.goal.completion
    else:
        assert runtime.goal.active
        report = completion_report(runtime.goal, runtime.context["verify_ledger"])
    assert tuple(r["status"] for r in report["verification"]["requirements"]) == wanted


def test_without_trusted_mapping_full_suite_does_not_claim_each_requirement_passed(tmp_path, monkeypatch):
    runtime, call, _ = make_case(tmp_path, monkeypatch, bind=False)
    submit(call, "return name.strip().lower()")
    assert call("run_tests").metadata["test_ok"]
    call("goal_complete")
    assert runtime.goal.outcome == "done"
    assert [r["status"] for r in runtime.goal.completion["verification"]["requirements"]] == ["unbound", "unbound"]


def test_external_edit_and_checkpoint_invalidate_requirement_evidence(tmp_path, monkeypatch):
    from agent.persistence.recovery import checkpoint_state, restore_state, validate_state

    runtime, call, test_file = make_case(tmp_path, monkeypatch)
    submit(call, "return name.strip().lower()")
    ledger = runtime.context["verify_ledger"]
    assert call("run_tests").metadata["test_ok"]
    assert all(r["status"] == "passed" for r in requirement_evidence(runtime.goal, ledger))
    runtime._contract_identity = contract_id(runtime.goal.spec)
    state = json.loads(json.dumps(checkpoint_state(runtime)))
    validate_state(runtime, state)
    restore_state(runtime, state)
    assert all(r["status"] == "unverified" for r in requirement_evidence(runtime.goal, ledger))
    assert call("run_tests").metadata["test_ok"]
    assert all(r["status"] == "passed" for r in requirement_evidence(runtime.goal, ledger))
    test_file.write_text("def test_strip(): assert True\ndef test_lower(): assert True\n", encoding="utf-8")
    assert all(r["status"] == "unverified" for r in requirement_evidence(runtime.goal, ledger))
    assert call("run_tests", force=True).metadata["test_ok"]
    assert all(r["checks"][0]["status"] == "test_changed" for r in requirement_evidence(runtime.goal, ledger))
    call("goal_complete")
    assert runtime.goal.active


def test_binding_rejects_invalid_index_and_writable_or_external_test(tmp_path, monkeypatch):
    runtime, _, _ = make_case(tmp_path, monkeypatch, bind=False)
    spec = runtime.goal.spec
    with pytest.raises(ValueError):
        bind_requirement_checks(spec, (declaration("不存在的需求", "tests/test_reader.py::test_strip"),))
    with pytest.raises(ValueError):
        bind_requirement_checks(spec, (declaration("去除首尾空格", "../test_reader.py::test_strip"),))
    writable = replace(spec, write_scope=(*spec.write_scope, "tests/test_reader.py"))
    with pytest.raises(ValueError):
        bind_requirement_checks(writable, (declaration("去除首尾空格", "tests/test_reader.py::test_strip"),))


def test_binding_follows_requirement_content_when_model_reorders(tmp_path, monkeypatch):
    runtime, call, _ = make_case(tmp_path, monkeypatch, reverse=True)
    spec = runtime.goal.spec
    assert [(check.requirement_id, check.nodeid) for check in spec.requirement_checks] == [
        (1, "tests/test_reader.py::test_strip"), (0, "tests/test_reader.py::test_lower")]
    task = spec.plan.tasks[0]
    with pytest.raises(ValueError):
        replace(spec, plan=replace(spec.plan, tasks=(replace(task, requirements=tuple(reversed(task.requirements))),
                                                     *spec.plan.tasks[1:])))
    submit(call, "return name.strip()")
    call("run_tests")
    rows = requirement_evidence(runtime.goal, runtime.context["verify_ledger"])
    assert [(r["value"], r["status"]) for r in rows] == [("统一转小写", "failed"), ("去除首尾空格", "passed")]
