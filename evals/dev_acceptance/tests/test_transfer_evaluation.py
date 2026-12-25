"""Trust boundaries and denominators for the frozen repeated transfer measurement."""
import ast
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess

import pytest

from dev_acceptance.catalog import get_cases, suite_manifest
from dev_acceptance.cases import CASES
from dev_acceptance.grader import public_files
from dev_acceptance.reporting import cost_summary, summarize
import dev_acceptance.run as runner


def test_repository_test_contract_only_writes_new_tests_in_upstream_directory(tmp_path):
    from agent.contracts import PlanProgress, tool_guard
    from dev_acceptance.repository_runtime import repository_spec
    from tools.executor import ToolCall
    from tools.workspace_policy import WorkspacePolicy

    policy = WorkspacePolicy("src", True, ("testing/test_existing.py",), ("testing",))
    assert WorkspacePolicy.from_dict(policy.to_dict()) == policy
    spec = repository_spec(tmp_path, "Write regression tests", policy, {"kind": "test_generation"})
    progress = PlanProgress(spec.plan)
    for path in ("src/module.py", "testing/test_existing.py", "testing/conftest.py", "tests/test_new.py"):
        assert tool_guard(spec, progress, ToolCall("write", "write", {"path": path}))
    assert tool_guard(spec, progress, ToolCall("write", "write", {"path": "testing/test_new.py"})) is None
    assert tool_guard(spec, progress, ToolCall("verify", "run_tests", {}))


def row(case=CASES[0], repeat=1, outcome="done", artifact=True, eligible=True, **extra):
    return {"id": case.id, "kind": case.kind, "repeat_index": repeat,
            "agent": {"outcome": outcome, "tokens": [100, 10], "tokens_complete": True},
            "artifact_passed": artifact, "workflow_done": outcome == "done", "budget_exhausted": outcome == "timeout",
            "eligible_for_capability_metrics": eligible, "agent_wall_seconds": 4, **extra}


def report(rows, cases=(CASES[0],), repeats=3, complete=True):
    return summarize(rows, cases, repeats, "pilot", complete=complete, manifest={})


def test_transfer_suite_is_distinct_balanced_and_frozen():
    cases = get_cases("transfer")
    assert len(cases) == len({c.id for c in cases}) == 12
    assert not {c.module for c in cases} & {c.module for c in CASES}
    for kind in ("fix", "feature", "test_generation"):
        assert sum(c.kind == kind for c in cases) == 4
    manifest = suite_manifest("transfer", cases)
    changed = (replace(cases[0], hidden=cases[0].hidden + "\n# changed acceptance\n"), *cases[1:])
    assert suite_manifest("transfer", changed)["public_fingerprint"] == manifest["public_fingerprint"]
    assert suite_manifest("transfer", changed)["evaluation_fingerprint"] != manifest["evaluation_fingerprint"]
    for case in cases:
        for code in (case.initial, case.oracle, case.visible, case.hidden, case.generated_tests,
                     case.overconstraint, *case.mutants, *case.equivalents):
            ast.parse(code)
        assert set(public_files(case)) == {case.module, "README.md", "pytest.ini", "tests/test_existing.py"}
        if case.kind == "test_generation":
            assert len(case.mutants) == 4 and len(case.equivalents) == 2 and case.overconstraint


@pytest.mark.parametrize("case", get_cases("transfer"), ids=lambda case: case.id)
def test_transfer_prompts_resolve_to_expected_plan_and_scope(tmp_path, case):
    from evals.legacy_goal_fixtures import Goal, resolve_goal
    from intent.signals import detect

    (tmp_path / ".git").mkdir()
    (tmp_path / case.module).write_text(case.initial, encoding="utf-8")
    text = case.goal + "\n需求：" + case.specification
    decision = resolve_goal(text, cwd=tmp_path, cascade_result=SimpleNamespace(signals=detect(text)))
    assert isinstance(decision, Goal)
    expected = {"fix": ["bugfix", "test_generation", "verification"],
                "feature": ["feature", "test_generation", "verification"],
                "test_generation": ["test_generation", "verification"]}
    assert [task.workflow for task in decision.spec.plan.tasks] == expected[case.kind]
    assert decision.spec.scope == (case.module,)


def test_csv_can_finish_after_tests_without_an_implementation_step(tmp_path, monkeypatch):
    import os
    import sys
    from agent.create_agent import _build_agent
    from evals.legacy_goal_fixtures import resolve_goal
    from dev_acceptance.grader import policy_for, setup
    from intent.signals import detect
    from tools.executor import ToolCall

    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    case = next(c for c in get_cases("transfer") if c.id == "transfer-tests-csv-escaping")
    setup(case, tmp_path)
    text = case.goal + "\n需求：" + case.specification
    decision = resolve_goal(text, cwd=tmp_path, cascade_result=SimpleNamespace(signals=detect(text)))
    runtime = _build_agent(tmp_path, tmp_path)
    runtime.goal.reset(text, replace(decision.spec, file_policy=policy_for(case)))
    path = "tests/test_csv_fields.py"

    def invoke(tool, **arguments):
        result = runtime.executor.execute(ToolCall(tool, tool, arguments))
        assert not result.is_error, result.content
        return result

    invoke("write", path=path, content=case.generated_tests)
    assert invoke("run_tests").metadata["test_ok"]
    invoke("complete_task", step_id=0, artifacts=[path])
    invoke("goal_complete")
    assert runtime.goal.outcome == "done"
    assert runtime.goal.progress.completed == [0, 1]
    assert (tmp_path / case.module).read_bytes() == case.initial.encode()


def test_joint_success_and_stability_use_every_scheduled_attempt():
    c1, c2 = CASES[:2]
    rows = [row(c1, repeat=i) for i in (1, 2, 3)]
    rows += [row(c2, repeat=i, outcome="timeout" if i == 3 else "done") for i in (1, 2, 3)]
    r = report(rows, cases=(c1, c2))
    assert r["by_kind"]["fix"]["joint_passed"] == 5
    assert r["by_kind"]["fix"]["joint_success_rate"] == 5 / 6
    assert r["by_kind"]["fix"]["stable_task_rate"] == .5
    assert r["by_kind"]["fix"]["stable_tasks"] == 1
    assert r["per_task"][1]["success_frequency"] == 2 / 3
    assert r["per_task"][1]["at_least_one_pass"] and not r["per_task"][1]["all_repeats_passed"]


def test_artifacts_without_normal_completion_are_not_joint_success():
    attempt = row(outcome="error", plan_diagnostic={"matches": False})
    r = report([attempt], repeats=1)
    assert r["by_kind"]["fix"]["artifact_passed"] == 1
    assert r["by_kind"]["fix"]["joint_passed"] == 0
    assert r["by_kind"]["fix"]["evaluated"] == 1
    assert r["by_kind"]["fix"]["stable_task_rate"] is None
    assert r["by_kind"]["fix"]["plan_diagnostic"] == {"evaluated": 1, "matched": 0, "match_rate": 0}


def test_environment_or_measurement_issue_makes_stability_unknown():
    rows = [row(repeat=1), row(repeat=2), row(repeat=3, outcome="environment_blocked", eligible=False)]
    r = report(rows)
    assert r["by_kind"]["fix"]["evaluated"] == 2
    assert r["by_kind"]["fix"]["environment_blocked"] == 1
    assert r["by_kind"]["fix"]["stability_unknown_tasks"] == 1
    assert r["per_task"][0]["all_repeats_passed"] is None
    rows[-1] = row(repeat=3, outcome="done", eligible=False, measurement_error=True)
    r = report(rows)
    assert r["by_kind"]["fix"]["measurement_errors"] == 1
    assert r["by_kind"]["fix"]["stable_task_rate"] is None


def test_partial_measurements_and_duplicates_are_not_complete():
    partial = report([row()], complete=False)
    assert partial["scheduled_attempts"] == 3 and partial["completed_attempts"] == 1
    assert partial["per_task"][0]["all_repeats_passed"] is None
    assert not partial["cost_all_scheduled_attempts_accounted_for"]
    with pytest.raises(ValueError, match="every scheduled"):
        report([row()])
    with pytest.raises(ValueError, match="duplicate"):
        report([row(), row()], repeats=2)
    with pytest.raises(ValueError, match="scheduled suite"):
        report([row(repeat=4)])


def test_failed_and_partial_usage_is_counted_and_missing_usage_is_not_zero():
    good = row()
    partial = row(repeat=2, outcome="timeout")
    partial["agent"]["tokens_complete"] = False
    missing = row(repeat=3, outcome="error")
    missing["agent"].pop("tokens")
    result = cost_summary([good, partial, missing])
    assert result["input_tokens"]["sum"] == 200
    assert result["input_tokens"]["observed"] == 2
    assert result["tokens_partial_attempts"] == result["tokens_missing_attempts"] == 1
    assert not result["all_tokens_complete"] and result["currency_cost"] is None
    assert cost_summary([])["input_tokens"]["sum"] is None


@pytest.mark.parametrize("mode", ["done", "crash", "timeout", "environment", "grader_error", "nonzero_after_done"])
def test_attempt_controller_classifies_failures_without_a_model_call(tmp_path, monkeypatch, mode):
    case = CASES[0]
    directory = tmp_path / mode
    observed = {}

    class Process:
        pid = 7654321
        returncode = 0
        waits = 0

        def __init__(self, argv, **kwargs):
            public = Path(argv[argv.index("--worker") + 1])
            result = Path(argv[argv.index("--result") + 1])
            data = json.loads(public.read_text(encoding="utf-8"))
            observed.update(data)
            assert set(data) == {"goal", "workspace", "file_policy"}
            workspace = Path(data["workspace"])
            assert (workspace / case.module).read_bytes() == case.initial.encode()
            assert not list(workspace.glob("*hidden*"))
            if mode in ("done", "grader_error", "nonzero_after_done"):
                monkeypatch.setenv("OPENCLAW_EVAL_ATTEMPT_ID", kwargs["env"]["OPENCLAW_EVAL_ATTEMPT_ID"])
                runner.publish_worker_result(result, {"outcome": "done", "completion": {"outcome": "done"},
                    "tokens": [100, 10], "tokens_complete": True, "tool_calls": 2,
                    "settings": {"plan": {"tasks": [{"workflow": "test_generation"}]},
                                 "explicit_scope": [case.module, "int/float"]}})
            else:
                runner.save(result.parent / "progress.json", {"tokens": [12, 3], "tool_calls": 0 if mode == "environment" else 2})
                runner.save(result.parent / "settings.json", {"model": "offline-test-double"})
                if mode == "timeout":
                    assert float(kwargs["env"]["OPENCLAW_EVAL_TASK_DEADLINE"]) > 0
                    (result.parent / "requests.jsonl").write_text(
                        '{"event":"request_start","request_id":1,"step":0}\n', encoding="utf-8")
                if mode == "environment":
                    kwargs["stdout"].write("APIConnectionError\n")
            self.returncode = 1 if mode in ("crash", "environment", "nonzero_after_done") else 0

        def wait(self, timeout=None):
            self.waits += 1
            if mode == "timeout" and self.waits == 1:
                raise subprocess.TimeoutExpired("offline-test-double", timeout)
            return self.returncode

    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(Popen=Process, TimeoutExpired=subprocess.TimeoutExpired, STDOUT=subprocess.STDOUT,
                                                            run=lambda *a, **k: None))
    monkeypatch.setattr(runner.os, "killpg", lambda *a: None, raising=False)
    from dev_acceptance import grader

    def judge(*args):
        if mode == "grader_error":
            raise RuntimeError("test grader failure")
        return {"passed": True}

    monkeypatch.setattr(grader, "grade", judge)
    r = runner.run_attempt(case, directory, 30, 1)
    assert observed["workspace"] == str((directory / "workspace").resolve())
    assert r["eligible_for_capability_metrics"] == (mode not in ("environment", "grader_error"))
    assert r["workflow_done"] == (mode in ("done", "grader_error"))
    if mode in ("done", "grader_error", "nonzero_after_done"):
        assert r["plan_diagnostic"]["matches"] is False
        assert r["plan_diagnostic"]["extra_scope_targets"] == ["int/float"]
    if mode == "timeout":
        assert r["budget_exhausted"] and not r["agent"]["tokens_complete"]
        assert r["agent"]["tokens"] == [12, 3]
        assert r["agent"]["requests"]["in_flight"][0]["request_id"] == 1
    if mode == "nonzero_after_done":
        assert r["agent"]["outcome"] == "worker_error"
    with pytest.raises(ValueError, match="already exists"):
        runner.run_attempt(case, directory, 30, 1)


def test_repeat_schedule_is_independent_reproducible_and_persisted(tmp_path, monkeypatch):
    paths = []
    from dev_acceptance import catalog
    monkeypatch.setattr(catalog, "implementation_fingerprint", lambda root: "fixed")

    def attempt(case, path, timeout, repeat):
        assert not path.exists()
        workspace = path / "workspace"
        workspace.mkdir(parents=True)
        (workspace / "marker.txt").write_text(str(repeat))
        paths.append(path)
        return row(case, repeat=repeat)

    monkeypatch.setattr(runner, "run_attempt", attempt)
    selected = [c.id for c in CASES[:2]]
    first = tmp_path / "first"
    first.mkdir()
    r = runner.execute(first, 30, selected, repeats=3, seed=17)
    second = tmp_path / "second"
    second.mkdir()
    r2 = runner.execute(second, 30, selected, repeats=3, seed=17)
    assert len(set(paths)) == 12
    assert r["manifest"]["schedule"] == r2["manifest"]["schedule"]
    assert r["by_kind"]["fix"]["stable_tasks"] == 2
    assert json.loads((first / "results.json").read_text())["complete"]
    assert all(f"repeat_{row['repeat_index']:03}" in str(paths[i]) for i, row in enumerate(r["tasks"]))


def test_context_ab_pairs_independent_attempts_and_preserves_missing_writes(tmp_path, monkeypatch):
    folders = []
    selected = [c.id for c in CASES[:2]]

    def attempt(case, folder, timeout, repeat, *, preload=False):
        assert not folder.exists() and timeout == 300 and repeat == 1
        folder.mkdir(parents=True)
        folders.append((case.id, folder.parent.name, preload))
        first = None if case.id == selected[1] and not preload else {
            "seconds": 5 if preload else 15, "requests": 1 if preload else 3,
        }
        return row(case, repeat=repeat, first_write=first)

    monkeypatch.setattr(runner, "run_attempt", attempt)
    result = runner.execute(tmp_path, 300, selected, public_context="ab")
    assert result["complete"] and result["scheduled_attempts"] == 4
    assert folders == [(selected[0], "control", False), (selected[0], "preload", True),
                       (selected[1], "preload", True), (selected[1], "control", False)]
    pairs = {pair["id"]: pair for pair in result["pairs"]}
    assert pairs[selected[0]]["first_write_requests_preload_minus_control"] == -2
    assert pairs[selected[0]]["first_write_seconds_preload_minus_control"] == -10
    assert pairs[selected[1]]["first_write_seconds_preload_minus_control"] is None
    assert result["arms"]["control"]["first_write"]["unobserved"] == 1
    assert result["arms"]["preload"]["first_write"]["observed"] == 2


@pytest.mark.parametrize(("preload", "max_steps"), [(False, None), (True, None), (False, 2), (False, 4)])
def test_worker_initial_context_and_first_write_are_observable(tmp_path, monkeypatch, preload, max_steps):
    import os
    import time
    import dotenv
    from agent.routing import structured_turn
    from core import llm_client, llm_config
    from core.request_budget import request_budget
    from dev_acceptance.grader import policy_for, setup
    from intent.interpretation import Action, Claim, Interpretation, Operand, Reading

    case = CASES[0]
    workspace = tmp_path / "workspace"
    setup(case, workspace)
    data = {"goal": case.goal + "\n需求：" + case.specification, "workspace": str(workspace),
            "file_policy": policy_for(case).to_dict()}
    objective = data["goal"]
    reading = Reading(Claim("request", objective), (Claim("workspace_change", objective),),
                      (Action(Claim("modify", case.goal), (Operand(case.module, case.module),)),))
    monkeypatch.setattr(structured_turn, "interpret", lambda *args, **kwargs: Interpretation("model", reading))
    if preload:
        data["initial_public_files"] = public_files(case)
    if max_steps is not None:
        data["max_steps_per_flow"] = max_steps
    public = tmp_path / "public.json"
    runner.save(public, data)
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: None)
    provider = SimpleNamespace(api_key="unused", kind="test-double")
    monkeypatch.setattr(llm_config, "get_config", lambda **kwargs: SimpleNamespace(
        resolve_tier=lambda tier: (provider, "fake-model")))
    monkeypatch.setattr(llm_client, "get_client", lambda: SimpleNamespace(
        reset_tokens=lambda: None, total_tokens=lambda: (20, 5)))
    # Worker mutates process configuration and cwd. Isolate its state in this test.
    monkeypatch.setattr(runner.os, "environ", dict(os.environ))
    started = time.monotonic()
    runner.os.environ.update(OPENCLAW_EVAL_TASK_STARTED=str(started),
                             OPENCLAW_EVAL_TASK_DEADLINE=str(started + 30))
    messages = []

    def model(**kwargs):
        messages.append(kwargs["messages"])
        request_budget.get().call(lambda **kw: SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2)),
            {"model": "fake-model"}, "test-double", 1, 30)
        if len(messages) == 1:
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": "write", "function": {"name": "write", "arguments": json.dumps({
                    "path": case.module, "content": case.oracle,
                })}},
            ]}
        if len(messages) == 2:
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": "stop", "function": {"name": "goal_complete", "arguments":
                    '{"status":"blocked","reason":"offline test double ended the run"}'}},
            ]}
        pytest.fail("unexpected extra model call")

    monkeypatch.setattr("agent.runtime.chat_node.call_llm", model)
    previous = Path.cwd()
    try:
        runner.worker(public, tmp_path / "agent.json")
    finally:
        os.chdir(previous)
    snapshots = [m["content"] for m in messages[0] if m["role"] == "user"
                 and "Initial public workspace snapshot." in m["content"]]
    assert len(snapshots) == int(preload)
    if preload:
        snapshot = json.loads(snapshots[0].split("the files have since changed.\n", 1)[1])
        assert snapshot["files"] == public_files(case)
        assert snapshot["root_entries"] == ["README.md", case.module, "pytest.ini", "tests/"]
    first = json.loads((tmp_path / "first_write.json").read_text(encoding="utf-8"))
    assert first["requests"] == 1 and first["tool"] == "write" and first["seconds"] >= 0
    report = json.loads((tmp_path / "agent.json").read_text(encoding="utf-8"))
    assert report["settings"]["intent"] == "web_structured"
    assert report["settings"]["max_steps_per_flow"] == (30 if max_steps is None else max_steps)
    assert report["outcome"] == ("max_steps" if max_steps == 2 else "blocked")
    assert len(messages) == (1 if max_steps == 2 else 2)


def test_code_change_stops_run_and_preserves_partial_report(tmp_path, monkeypatch):
    from dev_acceptance import catalog
    values = iter(("before", "changed"))
    monkeypatch.setattr(catalog, "implementation_fingerprint", lambda root: next(values))
    monkeypatch.setattr(runner, "run_attempt", lambda *a: pytest.fail("must stop before a model attempt"))
    with pytest.raises(ValueError, match="changed during"):
        runner.execute(tmp_path, 30, [CASES[0].id])
    partial = json.loads((tmp_path / "results.json").read_text())
    assert not partial["complete"] and partial["completed_attempts"] == 0
