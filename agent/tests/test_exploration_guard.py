import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.create_agent import ToolCallNode, _build_agent
from agent.verification.closeout_guard import CLOSEOUT_NUDGE_NOTE
from agent.runtime.exploration_guard import EXPLORATION_NUDGE_NOTE
from dev_acceptance.repository_runtime import repository_spec
from metrics import MetricsCollector
from tools.workspace_policy import WorkspacePolicy


def _runtime(root, *, kind="fix", variant="baseline"):
    (root / "src").mkdir()
    (root / "src" / "model.py").write_text("value = 1\n", encoding="utf-8")
    (root / "src" / "other.py").write_text("other = 0\n", encoding="utf-8")
    (root / "README.md").write_text("Project overview\n", encoding="utf-8")
    policy = WorkspacePolicy("src", kind == "test_generation", ("README.md", "tests/test_model.py"),
                             test_roots=("tests",))
    spec = repository_spec(root, "Check the project's calculation", policy, {"kind": kind, "variant": variant})
    runtime = _build_agent(root, root)
    runtime.goal.reset(spec.objective, spec)
    runtime.context["metrics_collector"] = MetricsCollector()
    return runtime


def _call(runtime, name, **kwargs):
    metrics = runtime.context["metrics_collector"]
    metrics.begin_step(iteration=0)
    ToolCallNode(runtime.context).exec({"tool_calls": [{
        "id": str(len(metrics.trace)),
        "function": {"name": name, "arguments": json.dumps(kwargs)},
    }]})
    return metrics.trace[-1]["note"]


def test_exploration_nudge_enters_next_model_context_and_is_recorded_once(tmp_path):
    runtime = _runtime(tmp_path)
    assert not _call(runtime, "read", path="src/model.py")
    assert not _call(runtime, "ls", path=".")
    assert not _call(runtime, "read", path="README.md")
    assert _call(runtime, "find", path=".", pattern="*.py") == EXPLORATION_NUDGE_NOTE
    message = runtime.conv_mem.build_context(runtime.system_prompt)[-1]
    assert message["role"] == "system"
    assert "src/model.py" in message["content"] and "one focused inspection" in message["content"]
    assert "README.md" not in message["content"]
    assert not _call(runtime, "grep", path="src", pattern="value")
    assert runtime.goal.progress.index == 0 and runtime.goal.active
    assert not _call(runtime, "edit", path="src/model.py", old_text="value = 1", new_text="value = 2")
    assert (tmp_path / "src" / "model.py").read_text(encoding="utf-8") == "value = 2\n"


def test_new_candidate_and_an_edit_prevent_premature_exploration_nudge(tmp_path):
    runtime = _runtime(tmp_path)
    assert not _call(runtime, "read", path="README.md")
    assert not _call(runtime, "read", path="src/missing.py")
    assert not _call(runtime, "find", path=".", pattern="*.py")
    assert not _call(runtime, "read", path="src/model.py")
    assert not _call(runtime, "ls", path=".")
    assert not _call(runtime, "read", path="README.md")
    assert not _call(runtime, "read", path="src/other.py")
    assert not _call(runtime, "grep", path="src", pattern="other")
    assert not _call(runtime, "edit", path="src/model.py", old_text="value = 1", new_text="value = 2")
    assert not _call(runtime, "ls", path="src")
    assert not _call(runtime, "find", path="src", pattern="*.py")
    assert not _call(runtime, "read", path="src/model.py")


def test_rejected_build_attempts_do_not_reset_the_stall_counter(tmp_path):
    runtime = _runtime(tmp_path)
    assert not _call(runtime, "read", path="model.py", cwd="src")
    assert not _call(runtime, "grep", path="src", pattern="value")
    assert not _call(runtime, "run_project_command", operation="build")
    assert _call(runtime, "run_project_command", operation="build") == EXPLORATION_NUDGE_NOTE
    trace = runtime.context["metrics_collector"].trace
    assert all(turn["tool_calls"][0]["error_kind"] == "mutation_blocked" for turn in trace[-2:])


def test_only_targeted_grep_matches_in_editable_files_identify_candidates(tmp_path):
    runtime = _runtime(tmp_path)
    trace = runtime.context["metrics_collector"].trace
    assert not _call(runtime, "grep", path="src", pattern="value")
    assert not _call(runtime, "grep", path="src/model.py", pattern="absent")
    assert not _call(runtime, "grep", path="README.md", pattern="Project")
    assert not _call(runtime, "ls", path=".")
    assert "matched_requested_file" not in trace[0]["tool_calls"][0]
    assert "matched_requested_file" not in trace[1]["tool_calls"][0]
    assert trace[2]["tool_calls"][0]["matched_requested_file"] is True
    assert not runtime.goal.exploration.candidates

    assert not _call(runtime, "grep", path="model.py", cwd="src", pattern="value")
    assert trace[-1]["tool_calls"][0]["matched_requested_file"] is True
    assert not _call(runtime, "grep", path="src/model.py", pattern="1")
    assert not _call(runtime, "read", path="README.md")
    assert _call(runtime, "find", path="src", pattern="*.py") == EXPLORATION_NUDGE_NOTE
    assert list(runtime.goal.exploration.candidates) == ["src/model.py"]


def _explore_after_write(runtime):
    assert not _call(runtime, "ls", path=".")
    assert not _call(runtime, "read", path="README.md")
    return _call(runtime, "find", path="src", pattern="*.py")


@pytest.mark.parametrize(("trace", "nudge_round"), [
    ("8365-reserve-2", 8), ("8365-reserve-15", 8),
    ("7490-baseline", None), ("8365-baseline", None),
])
def test_replay_test_generation_before_first_write(tmp_path, trace, nudge_round):
    # Each line preserves one real tool batch. IDs stand for distinct result previews.
    # The two baseline submissions passed the independent judge.
    fixture = Path(__file__).resolve().parents[2] / "evals" / "data" / "test_generation_exploration.jsonl"
    policy = WorkspacePolicy("src", True, (), test_roots=("testing",))
    spec = repository_spec(tmp_path, "Write a regression test", policy, {"kind": "test_generation"})
    runtime = _build_agent(tmp_path, tmp_path)
    runtime.goal.reset(spec.objective, spec)
    rounds = []
    batches = [row["calls"] for line in fixture.read_text(encoding="utf-8").splitlines()
               if (row := json.loads(line))["trace"] == trace]
    assert batches
    for index, batch in enumerate(batches, 1):
        calls = [SimpleNamespace(name=item["name"], arguments=item) for item in batch]
        results = [SimpleNamespace(is_error=item.get("is_error", False), content=item.get("result_id", "ok"),
                                   metadata=item) for item in batch]
        if runtime.goal.exploration.observe(runtime.goal, 0, calls, results):
            rounds.append(index)
    assert rounds == ([] if nudge_round is None else [nudge_round])


def test_generation_nudge_requires_both_readable_roles_and_counts_new_results(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, kind="test_generation", variant="candidate")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_model.py").write_text("def test_unit():\n    assert 1\n", encoding="utf-8")
    assert not _call(runtime, "read", path="src/model.py")
    for _ in range(4):
        assert not _call(runtime, "ls", path=".")
    assert not _call(runtime, "read", path="tests/test_model.py", limit=1)
    for _ in range(3):
        assert not _call(runtime, "ls", path="tests")
    assert not _call(runtime, "read", path="tests/test_model.py", offset=2)
    for _ in range(3):
        assert not _call(runtime, "read", path="tests/test_model.py", offset=2)
    monkeypatch.setattr(runtime.context["metrics_collector"], "note_turn", lambda: 2)
    assert _call(runtime, "ls", path="tests") == EXPLORATION_NUDGE_NOTE
    message = runtime.conv_mem.messages[-1]
    assert message["role"] == "system" and "essential fact" in message["content"]
    assert "src/model.py" in message["content"] and "tests/test_model.py" in message["content"]
    assert runtime.goal.active and not runtime.goal.progress.completed
    assert not _call(runtime, "write", path="tests/test_regression.py", content="def test_unit():\n    assert 2\n")
    assert (tmp_path / "tests/test_regression.py").is_file()


def test_generation_without_repository_policy_uses_package_tests_and_resets_on_new_goal(tmp_path):
    runtime = _runtime(tmp_path, kind="test_generation")
    spec = replace(runtime.goal.spec, file_policy=None)
    runtime.goal.reset(spec.objective, spec)
    for directory in ("pkg", "tests"):
        (tmp_path / directory).mkdir()
    (tmp_path / "pkg/__init__.py").touch()
    (tmp_path / "pkg/service.py").write_text("answer = 1\n", encoding="utf-8")
    (tmp_path / "tests/test_service.py").write_text("def test_answer(): pass\n", encoding="utf-8")
    assert not _call(runtime, "read", path="pkg/service.py")
    assert not _call(runtime, "grep", path="tests/test_service.py", pattern="test_answer")
    assert runtime.goal.exploration.test_evidence == {"test": "tests/test_service.py", "implementation": "pkg/service.py"}
    runtime.goal.reset(spec.objective, spec)
    assert not runtime.goal.exploration.test_evidence
    for _ in range(5):
        assert not _call(runtime, "ls", path=".")


def test_closeout_reminds_test_generation_to_register_real_artifact(tmp_path):
    runtime = _runtime(tmp_path, kind="test_generation", variant="candidate")
    assert not _explore_after_write(runtime)
    assert not _call(runtime, "write", path="tests/test_example.py", content="def test_example():\n    pass\n")
    assert _explore_after_write(runtime) == CLOSEOUT_NUDGE_NOTE
    text = runtime.conv_mem.messages[-1]["content"]
    assert 'complete_task(step_id=0, artifacts=["tests/test_example.py"])' in text
    assert "goal_complete({})" in text and "run_tests" not in text
    assert not _explore_after_write(runtime)
    assert runtime.goal.active and runtime.goal.progress.completed == []


def test_closeout_requires_current_validation_and_ignores_reverted_changes(tmp_path):
    runtime = _runtime(tmp_path, variant="candidate")
    path = "src/model.py"
    assert not _call(runtime, "edit", path=path, old_text="value = 1", new_text="value = 2")
    assert not _call(runtime, "edit", path=path, old_text="value = 2", new_text="value = 1")
    assert not _explore_after_write(runtime)
    assert not _call(runtime, "edit", path=path, old_text="value = 1", new_text="value = 2")
    assert _explore_after_write(runtime) == CLOSEOUT_NUDGE_NOTE
    text = runtime.conv_mem.messages[-1]["content"]
    assert text.index("run_tests({})") < text.index("complete_task(") and "require_passing_tests=true" in text
    ledger = runtime.context["verify_ledger"]
    ledger.note_verification(True, scope="full")
    ledger.last_verification = {"test_ok": True, "verify_scope": "full", "revision": ledger.revision}
    assert _explore_after_write(runtime) == CLOSEOUT_NUDGE_NOTE
    text = runtime.conv_mem.messages[-1]["content"]
    assert "The public suite is current" in text and "run_tests" not in text
