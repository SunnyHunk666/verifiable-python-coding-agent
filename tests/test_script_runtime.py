"""Script diagnosis contract controls. Docker execution is mocked explicitly here."""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent.runtime import script_runtime
from agent.contracts import PlanProgress, contract_id
from agent.create_agent import _build_agent, ToolCallNode
from agent.goal_resolver import Clarify, Goal
from evals.metrics import MetricsCollector
from tools.executor import ToolCall
from tools.execution.script_sandbox import ProjectRuntimeProfile, _classify, _copy_inputs, docker_argv, script_inputs
from tools.verification.verification_cache import fingerprint
from web.server import WebSession, resolve_structured_turn

IMAGE = "sha256:" + "a" * 64
REQUEST = "项目运行不了，入口是 main.py，帮我修好。"


def fixture(root, monkeypatch, *, tests=False, baseline_status="script_failed"):
    root = root.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    monkeypatch.delenv("OPENCLAW_SCRIPT_IMAGE_ID", raising=False)
    (root / "main.py").write_text("from config import get_port\nprint(get_port())\n", encoding="utf8")
    (root / "config.py").write_text("def get_port(): return int('8000a')\n", encoding="utf8")
    if tests:
        (root / "test_config.py").write_text("from config import get_port\ndef test_port(): assert get_port() == 8000\n")
    profile = ProjectRuntimeProfile("main.py", IMAGE)
    _, decision = resolve_structured_turn(REQUEST, root, WebSession(), runtime_profile=profile,
                                          client_factory=lambda: pytest.fail("No model needed"))
    assert isinstance(decision, Goal), decision
    calls = []
    def fake_runner(workspace, registered, exclude, *, deadline=None, python_args=None):
        assert registered == profile
        calls.append(python_args)
        fixed = "8000a" not in (workspace / "config.py").read_text()
        status = "passed" if fixed else baseline_status
        if python_args is not None:
            status = "passed" if fixed else "script_failed"
        code = 0 if status == "passed" else 1 if status in ("script_failed", "environment_blocked") else 124
        return {"profile": profile.identity, "image_id": IMAGE, "workspace": fingerprint(workspace, bounded=True, exclude=exclude),
                "status": status, "exit_code": code, "stdout": "1 passed\n" if python_args else "8000\n" if fixed else "",
                "stderr": "ValueError: invalid port" if status == "script_failed" else "", "duration_ms": 1.0}
    monkeypatch.setattr(script_runtime, "execute_script", fake_runner)
    runtime = _build_agent(root, root)
    runtime.goal.reset(REQUEST, decision.spec)
    sequence = iter(range(100))
    def call(tool, **args):
        return runtime.executor.execute(ToolCall(str(next(sequence)), tool, args))
    return runtime, call, calls


def discover(call):
    assert not call("read", path="config.py").is_error
    return call("complete_task", step_id=0, write_paths=["config.py"], evidence="Read the failing module")


def edit(call, *, fixed=True):
    assert not call("write", path="config.py", content="def get_port(): return int('8000' if True else '0')\n"
                    if fixed else "def get_port(): return int('8000a') + 1\n").is_error
    assert call("complete_task", step_id=1, artifacts=["config.py"]).metadata.get("step_receipt")


def test_registered_script_gate_and_trace(tmp_path, monkeypatch):
    runtime, call, calls = fixture(tmp_path, monkeypatch)
    spec = runtime.goal.spec
    assert spec.acceptance == "script_runtime" and spec.write_scope == ()
    assert [t.workflow for t in spec.plan.tasks] == ["discovery", "bugfix", "verification"]
    assert not discover(call).metadata.get("step_receipt")
    assert call("write", path="config.py", content="bad").is_error
    assert call("run_project", command="python another.py").is_error
    assert call("bash", command="python main.py").is_error
    result = call("run_project")
    assert result.metadata["script_runtime_stage"] == "baseline" and result.metadata["script_runtime"]["status"] == "script_failed"
    assert discover(call).metadata.get("step_receipt")
    assert call("run_project").is_error
    assert call("write", path="main.py", content="print('pass')").is_error
    edit(call)
    assert "run_project" in call("goal_complete").content
    collector = MetricsCollector()
    runtime.context["metrics_collector"] = collector
    collector.begin_step(0)
    terminal, _ = ToolCallNode(runtime.context).exec({"tool_calls": [{"id": "script-final", "type": "function",
        "function": {"name": "run_project", "arguments": "{}"}}]})
    assert terminal == "goal_done" and runtime.goal.outcome == "done"
    report = runtime.goal.completion["verification"]
    assert report["current"] and report["scope"] == "script_runtime"
    assert report["script_runtime"]["verdict"] == "failure_resolved"
    assert len(calls) == 2  # no hidden host re-execution
    trace = json.loads(json.dumps(collector.trace))
    assert trace[0]["tool_calls"][0]["script_runtime"]["status"] == "passed"


@pytest.mark.parametrize("status", ["passed", "environment_blocked", "timeout_or_terminated", "output_limit"])
def test_no_usable_baseline_blocks_discovery(tmp_path, monkeypatch, status):
    runtime, call, _ = fixture(tmp_path, monkeypatch, baseline_status=status)
    assert call("run_project").metadata["script_runtime"]["status"] == status
    assert not discover(call).metadata.get("step_receipt") and runtime.goal.progress.index == 0
    assert runtime.goal.progress.runtime_baseline is None


def test_failed_final_run_reopens_then_current_evidence_invalidates(tmp_path, monkeypatch):
    runtime, call, _ = fixture(tmp_path, monkeypatch)
    call("run_project")
    assert discover(call).metadata.get("step_receipt")
    edit(call, fixed=False)
    assert call("run_project").metadata["reopened_step"] == 1
    edit(call)
    assert call("run_project").metadata["script_runtime"]["status"] == "passed"
    (tmp_path / "config.py").write_text("def get_port(): return 9000\n")
    assert "Workspace changed" in call("goal_complete").content
    assert runtime.goal.active


def test_pytest_required_and_only_registered_container_commands(tmp_path, monkeypatch):
    runtime, call, calls = fixture(tmp_path, monkeypatch, tests=True)
    assert runtime.goal.spec.acceptance == "tests"
    call("run_project")
    assert discover(call).metadata.get("step_receipt")
    edit(call)
    assert call("run_project").metadata["script_runtime"]["status"] == "passed"
    assert "run_tests" in call("goal_complete").content
    assert call("run_tests", paths="test_config.py").is_error
    assert call("run_tests").metadata["test_ok"]
    assert calls[2] == ["-m", "compileall", "-q", "."] and calls[3][0] == "-c"
    call("goal_complete")
    assert runtime.goal.outcome == "done"


def test_baseline_checkpoint_and_profile_identity(tmp_path, monkeypatch):
    runtime, call, _ = fixture(tmp_path, monkeypatch)
    spec = runtime.goal.spec
    checkpoint = tmp_path / ".checkpoints"
    runtime.enable_checkpoint(checkpoint)
    call("run_project")
    assert discover(call).metadata.get("step_receipt")
    edit(call)
    baseline = deepcopy(runtime.goal.progress.runtime_baseline)
    state = runtime.goal.progress.to_dict()
    assert PlanProgress.from_dict(spec.plan, state).runtime_baseline == baseline
    runtime.flow.on_step(3, "chat")
    runtime._journal.close()
    restored = _build_agent(tmp_path, tmp_path)
    restored.goal.reset(spec.objective, spec)
    restored.enable_checkpoint(checkpoint)
    assert restored.goal.progress.runtime_baseline == baseline
    assert restored.context["verify_ledger"].script_runtime is None
    assert restored.goal.active
    assert restored.executor.execute(ToolCall("resumed-run-project", "run_project", {})).metadata["script_runtime"]["status"] == "passed"
    restored.executor.execute(ToolCall("resumed-goal-complete", "goal_complete", {}))
    assert restored.goal.outcome == "done"
    restored._journal.close()
    from dataclasses import replace
    assert contract_id(spec) != contract_id(replace(spec, runtime_profile=ProjectRuntimeProfile("main.py", "sha256:" + "b" * 64)))


def test_external_change_before_first_edit_rejects_stale_baseline(tmp_path, monkeypatch):
    runtime, call, _ = fixture(tmp_path, monkeypatch)
    call("run_project")
    assert discover(call).metadata.get("step_receipt")
    (tmp_path / "main.py").write_text("print('external change')\n")
    rejected = call("write", path="config.py", content="def get_port(): return 8000\n")
    assert rejected.is_error and "Workspace changed after script diagnosis" in rejected.content


def test_missing_pytest_environment_does_not_reopen_repair(tmp_path, monkeypatch):
    runtime, call, _ = fixture(tmp_path, monkeypatch, tests=True)
    call("run_project")
    assert discover(call).metadata.get("step_receipt")
    edit(call)
    assert call("run_project").metadata["script_runtime"]["status"] == "passed"
    original = script_runtime.execute_script
    def missing_pytest(*args, **kwargs):
        row = original(*args, **kwargs)
        if kwargs.get("python_args", [None])[0] == "-c":
            row.update(status="environment_blocked", exit_code=1, stderr="ModuleNotFoundError: pytest")
        return row
    monkeypatch.setattr(script_runtime, "execute_script", missing_pytest)
    failed = call("run_tests")
    assert failed.metadata["script_test_environment_blocked"] and not failed.metadata["test_ok"]
    assert runtime.goal.progress.index == 2
    call("goal_complete")
    assert runtime.goal.active


def test_explicit_route_and_missing_configuration(tmp_path, monkeypatch):
    (tmp_path / "main.py").touch()
    monkeypatch.delenv("OPENCLAW_SCRIPT_IMAGE_ID", raising=False)
    no_model = lambda: pytest.fail("No model needed")
    _, result = resolve_structured_turn(REQUEST, tmp_path, WebSession(), client_factory=no_model)
    assert isinstance(result, Clarify) and result.reason == "script_runtime_unavailable"
    session = WebSession()
    _, result = resolve_structured_turn("项目运行不了，帮我修好。", tmp_path, session, client_factory=no_model)
    assert isinstance(result, Clarify) and session.pending_script_repair
    monkeypatch.setenv("OPENCLAW_SCRIPT_IMAGE_ID", IMAGE)
    _, result = resolve_structured_turn("main.py", tmp_path, session, client_factory=no_model)
    assert isinstance(result, Goal) and result.spec.runtime_profile.entrypoint == "main.py"
    _, result = resolve_structured_turn(REQUEST, tmp_path, WebSession(), client_factory=no_model)
    assert isinstance(result, Goal) and result.spec.runtime_profile.entrypoint == "main.py"
    _, result = resolve_structured_turn("项目运行不了，帮我修好。", tmp_path, WebSession(), client_factory=no_model)
    assert isinstance(result, Clarify) and "入口" in result.question
    _, result = resolve_structured_turn("项目运行不了。", tmp_path, WebSession(), client_factory=no_model)
    assert result.reason == "workspace_findings"
    _, result = resolve_structured_turn("项目运行不了，运行命令是 python main.py，帮我修好。", tmp_path, WebSession(), client_factory=no_model)
    assert isinstance(result, Goal) and result.spec.runtime_profile.entrypoint == "main.py"


@pytest.mark.parametrize("entry", ["../main.py", "C:/main.py", "/main.py", ".secret/main.py", "-c.py", "main.txt", "a\\main.py"])
def test_profile_rejects_unsafe_or_nonpython_entry(entry):
    with pytest.raises(ValueError):
        ProjectRuntimeProfile(entry, IMAGE)


def test_copy_only_sources_and_docker_flags(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.py").write_text("print(1)")
    (root / ".env").write_text("mock-secret")
    (root / "private.txt").write_text("mock-private")
    dest = tmp_path / "clone"
    dest.mkdir()
    _, files = script_inputs(root, ())
    assert set(files) == {"main.py"}
    _copy_inputs(root, dest, files)
    assert sorted(p.name for p in dest.iterdir()) == ["main.py"]
    monkeypatch.setattr("tools.execution.script_sandbox.docker_executable", lambda: "docker")
    argv = docker_argv(dest, ProjectRuntimeProfile("main.py", IMAGE), "test-name", ["main.py"], 15)
    assert argv[-2:] == ["python", "main.py"] and IMAGE in argv
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert "--read-only" in argv and "--pids-limit" in argv and "--user" in argv
    assert str(root) not in " ".join(argv)
    assert "--pull" in argv and argv[argv.index("--pull") + 1] == "never"


@pytest.mark.parametrize("code,error,forced,status", [(0,"",None,"passed"),(1,"ValueError: bad",None,"script_failed"),
    (1,"ModuleNotFoundError: No module named 'dep'",None,"environment_blocked"),(125,"docker error",None,"environment_blocked"),
    (124,"",None,"timeout_or_terminated"),(0,"","output_limit","output_limit")])
def test_runtime_exit_classification(code,error,forced,status):
    assert _classify(code,error,forced) == status


def test_real_wrapper_never_invokes_runner_when_image_unavailable(tmp_path, monkeypatch):
    from tools.execution import script_sandbox
    (tmp_path / "main.py").write_text("print(1)")
    monkeypatch.setattr(script_sandbox, "require_local_docker", lambda: "unix:///fake.sock")
    monkeypatch.setattr(script_sandbox, "local_image_id", Mock(side_effect=RuntimeError("Docker unavailable")))
    child = Mock()
    monkeypatch.setattr(script_sandbox, "_bounded_process", child)
    result = script_sandbox.execute_script(tmp_path, ProjectRuntimeProfile("main.py", IMAGE))
    assert result["status"] == "environment_blocked" and result["exit_code"] is None
    child.assert_not_called()


def test_wrapper_snapshot_and_external_change_detection(tmp_path, monkeypatch):
    from tools.execution import script_sandbox
    root = tmp_path.resolve()
    (root / "main.py").write_text("print(1)")
    (root / ".env").write_text("not copied")
    monkeypatch.setattr(script_sandbox, "require_local_docker", lambda: "unix:///fake.sock")
    monkeypatch.setattr(script_sandbox, "local_image_id", lambda image, **kwargs: IMAGE)
    monkeypatch.setattr(script_sandbox, "docker_executable", lambda: "docker")
    def child(argv, name, timeout):
        mount = argv[argv.index("--mount") + 1]
        copy = Path(mount.split("source=", 1)[1].split(",target=", 1)[0])
        assert copy != root and not copy.is_relative_to(root) and (copy / "main.py").is_file()
        assert not (copy / ".env").exists()
        (root / "main.py").write_text("print(2)")  # simulate an external modification
        return 0, "1", "", None
    monkeypatch.setattr(script_sandbox, "_bounded_process", child)
    result = script_sandbox.execute_script(root, ProjectRuntimeProfile("main.py", IMAGE))
    assert result["status"] == "inputs_changed"


def test_bounded_output_and_exact_container_cleanup(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    from tools.execution import script_sandbox
    process = Mock()
    process.stdout = BytesIO(b"A" * (script_sandbox.MAX_OUTPUT + 1))
    process.stderr = BytesIO(b"err")
    process.poll.return_value = 0
    process.returncode = 0
    clean = Mock(return_value=SimpleNamespace(returncode=0, stderr=b""))
    monkeypatch.setattr(script_sandbox.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(script_sandbox.subprocess, "run", clean)
    code, stdout, stderr, status = script_sandbox._bounded_process(["docker", "run"], "openclaw-script-owned", 3)
    assert code == 0 and len(stdout) == script_sandbox.MAX_OUTPUT and stderr == "err" and status == "output_limit"
    assert clean.call_args.args[0] == ["docker", "rm", "-f", "openclaw-script-owned"]


def test_remote_docker_host_is_rejected_without_running_commands(monkeypatch):
    from tools.execution import docker_runtime
    monkeypatch.setenv("DOCKER_HOST", "tcp://192.0.2.1:2375")
    run = Mock()
    monkeypatch.setattr(docker_runtime.subprocess, "run", run)
    with pytest.raises(ValueError, match="Remote Docker"):
        docker_runtime.require_local_docker()
    run.assert_not_called()
