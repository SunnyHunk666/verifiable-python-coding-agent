"""Run real paired pytest over isolated local workspace copies, without an LLM."""
from copy import deepcopy
import os
from pathlib import Path
import sys

import pytest

from agent.contracts import PlanProgress, can_auto_complete
from agent.create_agent import _build_agent
from agent.verification.structured_pairs import current_pair_rows, snapshot_bytes
from tests.test_test_delivery import action, resolve
from tools.executor import ToolCall


def make_case(root, monkeypatch, *, feature=False):
    root = root.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    original = "def value(): return 1\n"
    (root / "a.py").write_bytes(original.encode())
    (root / "test_existing.py").write_text("def test_existing(): assert True\n", encoding="utf-8")
    clause = "给 a.py 添加功能" if feature else "修复 a.py"
    suffix = "给 a.py 写测试，保存到 test_new.py"
    text = clause + "；" + suffix
    spec = resolve(root, text, [action("modify", clause, targets=("a.py",)),
                                action("write_tests", suffix, targets=("test_new.py",), subjects=("a.py",))])
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, spec)
    seq = iter(range(100))
    def call(tool, **args):
        return runtime.executor.execute(ToolCall(str(next(seq)), tool, args))
    return runtime, call, original


def implement(call, content="def value(): return 2\n"):
    assert not call("write", path="a.py", content=content).is_error
    assert call("complete_task", step_id=0, artifacts=["a.py"]).metadata.get("step_receipt")


def submit_test(call, body):
    assert not call("write", path="test_new.py", content=body).is_error
    return call("complete_task", step_id=1, artifacts=["test_new.py"])


def test_real_pair_rejects_irrelevant_green_tests_and_reopens_test_step(tmp_path, monkeypatch):
    runtime, call, original = make_case(tmp_path, monkeypatch)
    implement(call)
    assert submit_test(call, "from a import value\ndef test_trivial(): value()\n").metadata.get("step_receipt")
    result = call("run_tests")
    assert result.metadata["test_ok"]
    assert result.metadata["structured_pairs"][0]["verdict"] == "passes_both"
    assert result.metadata["reopened_step"] == 1
    assert runtime.goal.progress.completed == [0]
    assert (tmp_path / "a.py").read_text() == "def value(): return 2\n"
    assert submit_test(call, "from a import value\ndef test_value(): assert value() == 2\n").metadata.get("step_receipt")
    result = call("run_tests")
    pair = result.metadata["structured_pairs"][0]
    assert pair["verdict"] == "distinguishes_change"
    assert set(pair["base"]["nodes"]) == {"test_new.py::test_value"}
    assert pair["base"]["status"] == "call_failed" and pair["submitted"]["status"] == "all_passed"
    assert snapshot_bytes(runtime.goal.progress.implementation_baselines["0"]["a.py"]) == original.encode()
    assert call("run_tests").metadata["structured_pairs_reused"]
    assert can_auto_complete(runtime.goal, runtime.context["verify_ledger"])
    call("goal_complete")
    assert runtime.goal.outcome == "done"


def test_preexisting_test_in_same_file_does_not_supply_pair_witness(tmp_path, monkeypatch):
    runtime, call, _ = make_case(tmp_path, monkeypatch)
    old = "from a import value\ndef test_preexisting(): assert value() == 2\n"
    (tmp_path / "test_new.py").write_bytes(old.encode())
    implement(call)
    receipt = submit_test(call, old + "def test_trivial(): value()\n").metadata["step_receipt"]
    assert receipt["test_nodes"] == {"test_new.py": ["test_trivial"]}
    result = call("run_tests")
    pair = result.metadata["structured_pairs"][0]
    assert pair["verdict"] == "passes_both"
    assert set(pair["base"]["nodes"]) == {"test_new.py::test_trivial"}
    assert runtime.goal.active and result.metadata["reopened_step"] == 1


def test_structured_pair_and_gate_are_preserved_in_formal_trace(tmp_path, monkeypatch):
    import json
    from agent.create_agent import ToolCallNode
    from evals.metrics import MetricsCollector
    runtime, call, _ = make_case(tmp_path, monkeypatch)
    implement(call)
    assert not call("write", path="test_new.py", content="def test_empty(): return True\n").is_error
    collector = MetricsCollector()
    runtime.context["metrics_collector"] = collector
    node = ToolCallNode(runtime.context)
    sequence = iter(range(4))
    def traced(name, arguments):
        index = next(sequence)
        collector.begin_step(index)
        return node.exec({"tool_calls": [{"id": f"trace-{index}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}]})
    traced("complete_task", {"step_id": 1, "artifacts": ["test_new.py"]})
    assert collector.trace[0]["tool_calls"][0]["step_rejection"]["code"] == "empty_test_body"
    traced("goal_complete", {})
    denied = collector.trace[1]["tool_calls"][0]["completion_gate"]
    assert denied["status"] == "rejected" and denied["step_before"] == denied["step_after"] == 1
    assert submit_test(call, "from a import value\ndef test_weak(): value()\n").metadata.get("step_receipt")
    traced("run_tests", {})
    failed_pair = collector.trace[2]["tool_calls"][0]
    assert failed_pair["structured_pairs"][0]["verdict"] == "passes_both" and failed_pair["reopened_step"] == 1
    assert submit_test(call, "from a import value\ndef test_value(): assert value() == 2\n").metadata.get("step_receipt")
    terminal, _ = traced("run_tests", {})
    assert terminal == "goal_done"
    trace = json.loads(json.dumps(collector.trace))
    run = trace[3]["tool_calls"][0]
    assert run["test_ok"] and run["revision"] is not None and run["inputs_stable"]
    assert run["structured_pairs"][0]["verdict"] == "distinguishes_change"
    assert run["test_delivery"][0]["status"] == "passed"
    assert any(c["command"].startswith("python -m pytest") and c["counts"]["passed"] > 0
               for c in run["verification"]["commands"])
    event = trace[3]["runtime_events"][0]
    assert event["kind"] == "automatic_completion" and event["completion_gate"]["status"] == "approved"
    assert len(trace[3]["tool_calls"]) == 1  # runtime closeout is not an extra model tool call


def test_green_before_registration_cannot_bypass_pair(tmp_path, monkeypatch):
    runtime, call, _ = make_case(tmp_path, monkeypatch)
    implement(call)
    assert not call("write", path="test_new.py", content="from a import value\ndef test_value(): assert value() == 2\n").is_error
    result = call("run_tests")
    assert result.metadata["test_ok"] and "structured_pairs" not in result.metadata
    submitted = call("complete_task", step_id=1, artifacts=["test_new.py"])
    assert submitted.metadata.get("step_receipt") and "paired evidence" in submitted.content
    assert "paired evidence" in call("goal_complete").content
    assert runtime.goal.active
    result = call("run_tests")
    assert result.metadata["structured_pairs"][0]["verdict"] == "distinguishes_change"
    assert call("complete_task", step_id=2).metadata.get("step_receipt")
    assert can_auto_complete(runtime.goal, runtime.context["verify_ledger"])
    call("goal_complete")
    assert runtime.goal.outcome == "done"


def test_feature_collection_failure_is_not_evidence(tmp_path, monkeypatch):
    runtime, call, _ = make_case(tmp_path, monkeypatch, feature=True)
    implement(call, "def value(): return 1\ndef new_feature(): return 2\n")
    assert submit_test(call, "from a import new_feature\ndef test_new(): assert new_feature() == 2\n").metadata.get("step_receipt")
    result = call("run_tests")
    pair = result.metadata["structured_pairs"][0]
    assert pair["verdict"] == "unusable_execution" and pair["base"]["status"] == "collection_error"
    assert runtime.goal.active and result.metadata["reopened_step"] == 1
    assert submit_test(call, "def test_new():\n    from a import new_feature\n    assert new_feature() == 2\n").metadata.get("step_receipt")
    assert call("run_tests").metadata["structured_pairs"][0]["verdict"] == "distinguishes_change"
    call("goal_complete")
    assert runtime.goal.outcome == "done"


def test_snapshot_persists_before_multiple_edits_and_is_validated(tmp_path, monkeypatch):
    runtime, call, original = make_case(tmp_path, monkeypatch)
    checkpoint = tmp_path / ".checkpoints"
    runtime.enable_checkpoint(checkpoint)
    assert not call("write", path="a.py", content="def value(): return 99\n").is_error
    implement(call)
    state = runtime.goal.progress.to_dict()
    assert snapshot_bytes(state["implementation_baselines"]["0"]["a.py"]) == original.encode()
    restored = PlanProgress.from_dict(runtime.goal.spec.plan, state)
    assert restored.implementation_baselines == state["implementation_baselines"]
    forged = deepcopy(state)
    forged["implementation_baselines"]["0"]["a.py"]["content"] = "AAAA"
    with pytest.raises(ValueError, match="digest mismatch"):
        PlanProgress.from_dict(runtime.goal.spec.plan, forged)
    runtime.flow.on_step(3, "chat")
    runtime._journal.close()
    spec = runtime.goal.spec
    runtime = _build_agent(tmp_path, tmp_path)
    runtime.goal.reset(spec.objective, spec)
    runtime.enable_checkpoint(checkpoint)
    assert runtime.goal.progress.index == 1
    assert snapshot_bytes(runtime.goal.progress.implementation_baselines["0"]["a.py"]) == original.encode()
    runtime._journal.close()


def test_external_change_invalidates_pair(tmp_path, monkeypatch):
    runtime, call, _ = make_case(tmp_path, monkeypatch)
    implement(call)
    assert submit_test(call, "from a import value\ndef test_value(): assert value() == 2\n").metadata.get("step_receipt")
    assert call("run_tests").metadata["structured_pairs"][0]["verdict"] == "distinguishes_change"
    (tmp_path / "a.py").write_text("def value(): return 3\n")
    call("goal_complete")
    assert runtime.goal.active
    assert current_pair_rows(runtime.goal, runtime.context["verify_ledger"]) == []


def test_missing_old_snapshot_cannot_be_recaptured_after_edit(tmp_path, monkeypatch):
    runtime, call, _ = make_case(tmp_path, monkeypatch)
    assert not call("write", path="a.py", content="def value(): return 99\n").is_error
    # Simulate an old checkpoint that only recorded the original file hash.
    runtime.goal.progress.implementation_baselines.clear()
    result = call("write", path="a.py", content="def value(): return 2\n")
    assert result.is_error and "cannot capture after edits" in result.content
    assert (tmp_path / "a.py").read_text() == "def value(): return 99\n"


def test_new_module_baseline_represents_absence(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    text = "创建 a.py；给 a.py 编写测试，保存到 test_new.py"
    spec = resolve(root, text, [action("create", "创建 a.py", targets=("a.py",)),
                                action("write_tests", "给 a.py 编写测试，保存到 test_new.py",
                                       targets=("test_new.py",), subjects=("a.py",))])
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, spec)
    seq = iter(range(30))
    def call(tool, **args):
        return runtime.executor.execute(ToolCall(str(next(seq)), tool, args))
    implement(call)
    assert runtime.goal.progress.implementation_baselines == {"0": {"a.py": None}}
    assert submit_test(call, "def test_value():\n    from a import value\n    assert value() == 2\n").metadata.get("step_receipt")
    pair = call("run_tests").metadata["structured_pairs"][0]
    assert pair["verdict"] == "distinguishes_change"
    assert (root / "a.py").is_file()
    call("goal_complete")
    assert runtime.goal.outcome == "done"


def test_multiple_subjects_share_one_explicit_comparison_group(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    for file in ("a.py", "b.py"):
        (root / file).write_text("value = 1\n")
    text = "修复 a.py；给 b.py 添加功能；给 a.py 和 b.py 编写测试，保存到 test_both.py"
    spec = resolve(root, text, [action("modify", "修复 a.py", targets=("a.py",)),
                                action("modify", "给 b.py 添加功能", targets=("b.py",)),
                                action("write_tests", "给 a.py 和 b.py 编写测试，保存到 test_both.py",
                                       targets=("test_both.py",), subjects=("a.py", "b.py"))])
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, spec)
    seq = iter(range(30))
    def call(tool, **args):
        return runtime.executor.execute(ToolCall(str(next(seq)), tool, args))
    for step, file in enumerate(("a.py", "b.py")):
        assert not call("write", path=file, content="value = 2\n").is_error
        assert call("complete_task", step_id=step, artifacts=[file]).metadata.get("step_receipt")
    assert not call("write", path="test_both.py", content=("from a import value as a\nfrom b import value as b\n"
        "def test_both(): assert a + b == 4\n")).is_error
    assert call("complete_task", step_id=2, artifacts=["test_both.py"]).metadata.get("step_receipt")
    pairs = call("run_tests").metadata["structured_pairs"]
    assert len(pairs) == 1 and pairs[0]["related_steps"] == [0, 1]
    assert pairs[0]["reverted_files"] == ["a.py", "b.py"] and pairs[0]["verdict"] == "distinguishes_change"
    call("goal_complete")
    assert runtime.goal.outcome == "done"


def test_two_related_steps_on_same_file_use_earliest_original(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    original = "def value(): return 1\n"
    first = "def value(): return 2\n"
    (root / "a.py").write_bytes(original.encode())
    text = "修复 a.py；给 a.py 添加功能；给 a.py 编写测试，保存到 test_new.py"
    spec = resolve(root, text, [action("modify", "修复 a.py", targets=("a.py",)),
                                action("modify", "给 a.py 添加功能", targets=("a.py",)),
                                action("write_tests", "给 a.py 编写测试，保存到 test_new.py",
                                       targets=("test_new.py",), subjects=("a.py",))])
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, spec)
    seq = iter(range(30))
    def call(tool, **args):
        return runtime.executor.execute(ToolCall(str(next(seq)), tool, args))
    implement(call, first)
    assert not call("write", path="a.py", content=first + "def extra(): return 3\n").is_error
    assert call("complete_task", step_id=1, artifacts=["a.py"]).metadata.get("step_receipt")
    assert snapshot_bytes(runtime.goal.progress.implementation_baselines["0"]["a.py"]) == original.encode()
    assert snapshot_bytes(runtime.goal.progress.implementation_baselines["1"]["a.py"]).decode().splitlines() == first.splitlines()
    assert not call("write", path="test_new.py", content=("from a import value\ndef test_value(): assert value() == 2\n"
        "def test_extra():\n    from a import extra\n    assert extra() == 3\n")).is_error
    assert call("complete_task", step_id=2, artifacts=["test_new.py"]).metadata.get("step_receipt")
    pair = call("run_tests").metadata["structured_pairs"][0]
    assert pair["related_steps"] == [0, 1] and pair["reverted_files"] == ["a.py"]
    assert pair["verdict"] == "distinguishes_change"
    assert pair["base"]["nodes"]["test_new.py::test_value"]["phases"]["call"]["outcome"] == "failed"
    call("goal_complete")
    assert runtime.goal.outcome == "done"
