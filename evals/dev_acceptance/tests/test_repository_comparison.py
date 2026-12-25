import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.contracts import tool_guard
from agent.create_agent import goal_message
from evals.dev_acceptance.pytest_evidence import Evidence
from evals.dev_acceptance.repository_runtime import configure_repository_tools, repository_spec
from evals.local_bench import repo_compare, repo_pilot
from tools.workspace_policy import WorkspacePolicy


def test_git_source_state_tracks_staged_untracked_and_ignored_inputs(tmp_path):
    from evals.dev_acceptance.agent_source import git_source_state
    from tools.git_boundary import initialize_public_repo

    assert git_source_state(tmp_path) == {"commit": None, "dirty": None}
    (tmp_path / ".gitignore").write_text("reports/\n", encoding="utf-8")
    initialize_public_repo(tmp_path)
    head = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports/result.json").write_text("{}", encoding="utf-8")
    assert git_source_state(tmp_path) == {"commit": head, "dirty": False}
    (tmp_path / "new.py").write_text("x = 1\n", encoding="utf-8")
    assert git_source_state(tmp_path) == {"commit": head, "dirty": True}
    subprocess.run(["git", "-C", str(tmp_path), "add", "--", "new.py"], check=True)
    assert git_source_state(tmp_path) == {"commit": head, "dirty": True}


def test_evidence_uses_modern_path_or_legacy_fspath(tmp_path):
    evidence = Evidence(tmp_path)
    evidence.pytest_collection_finish(SimpleNamespace(items=[
        SimpleNamespace(nodeid="modern", path=tmp_path / "test_modern.py"),
        SimpleNamespace(nodeid="legacy", fspath=tmp_path / "test_legacy.py"),
    ]))
    assert {key: item["file"] for key, item in evidence.items.items()} == {
        "modern": "test_modern.py", "legacy": "test_legacy.py",
    }


def test_repository_test_generation_advertises_the_tools_it_can_use(tmp_path):
    policy = WorkspacePolicy("src", True, (), ("testing",))
    tools = [
        SimpleNamespace(name=name, to_llm_format=lambda: {})
        for name in ("write", "read", "scratch_check", "run_tests", "bash", "complete_task", "goal_complete")
    ]
    runtime = SimpleNamespace(executor=SimpleNamespace(tools=tools.copy()), context={})
    spec = repository_spec(tmp_path, "Write regression tests", policy,
                           {"kind": "test_generation", "variant": "candidate"})
    configure_repository_tools(runtime, spec)
    assert set(runtime.executor.tool_map) == {"write", "read", "complete_task", "goal_complete"}
    prompt = goal_message(SimpleNamespace(spec=spec, text=spec.objective))["content"]
    assert "run_tests" not in prompt and "scratch_check" not in prompt
    assert "one minimal regression test" in prompt
    assert "Each assertion should follow from the issue" in prompt
    assert "structured outcomes such as assert_outcomes" in prompt
    assert "Assert exact output text only when the text itself is required" in prompt
    assert "a distinct behavior required by the issue" in prompt
    batch = prompt.split("submit one ordered tool batch:", 1)[1]
    assert batch.index("write the new test_*.py") < batch.index("complete_task") < batch.index("goal_complete")
    call = SimpleNamespace(name="write", arguments={"path": "testing/probe.py"})
    assert "scratch_check" not in tool_guard(spec, None, call)


@pytest.mark.parametrize("variant", ["baseline", "candidate"])
def test_repository_evaluation_disables_scratch_and_rejects_private_paths(tmp_path, variant):
    from agent.create_agent import _build_agent
    from tools.executor import ToolCall

    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("value = 1\n", encoding="utf-8")
    private = tmp_path / "mock_reference.py"
    private.write_text("private_marker = 'grading only'\n", encoding="utf-8")
    spec = repository_spec(root, "Fix app.py", WorkspacePolicy("app.py", False, ()),
                           {"kind": "fix", "variant": variant})
    runtime = _build_agent(root, root)
    runtime.goal.reset(spec.objective, spec)
    configure_repository_tools(runtime, spec)
    execute = runtime.executor.execute
    assert "scratch_check" not in runtime.executor.tool_map
    assert all(tool["function"]["name"] != "scratch_check" for tool in runtime.context["tools"])
    assert "scratch_check" not in goal_message(runtime.goal)["content"]
    assert not execute(ToolCall("public", "read", {"path": "app.py"})).is_error
    assert execute(ToolCall("outside", "read", {"path": str(private)})).is_error

    scratch = execute(ToolCall("scratch", "scratch_check", {
        "code": f"from pathlib import Path\nprint(Path({str(private)!r}).read_text())\n",
    }))
    assert scratch.is_error and scratch.metadata["error_kind"] == "mutation_blocked"
    assert "private_marker" not in scratch.content
    assert not (root / "_scratch").exists()


def test_docker_verification_mounts_only_the_current_workspace(tmp_path, monkeypatch):
    import shlex
    from evals.dev_acceptance import repository_container, repository_runtime

    root = tmp_path / "repo"
    root.mkdir()
    docker = tmp_path / "docker"
    monkeypatch.setattr(repository_container, "docker_executable", lambda: str(docker))
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="passed", stderr="")

    monkeypatch.setattr(repository_runtime.subprocess, "run", run)
    image = "sha256:local-image"
    runner = repository_runtime.public_validation_runner(root, {
        "package_root": ".", "python": sys.executable, "public_tests": ["tests/test_case.py"], "docker_image": image,
    }, tmp_path)
    target = shlex.quote(str(root / "tests" / "test_case.py"))
    assert runner(f"python -m pytest -q {target}", root, 10) == (0, "passed")
    argv = calls[0]
    assert argv[0] == str(docker) and argv[argv.index("--network") + 1] == "none"
    assert argv.count("--mount") == 1
    assert argv[argv.index("--mount") + 1] == f"type=bind,source={root.resolve()},target=/workspace,readonly"
    assert image in argv and argv[-1] == "tests/test_case.py"
    assert sys.executable not in argv
    assert runner(f"python -m pytest -q {target}::test_expected", root, 10) == (0, "passed")
    assert calls[-1][-1] == "tests/test_case.py::test_expected"


def test_retention_public_runner_isolates_fixture_and_preserves_assertions(tmp_path, monkeypatch):
    from hashlib import sha256
    from evals.dev_acceptance import repository_container, repository_runtime, retention_fixture
    from evals.local_bench.retention_fixture_audit import verify_fixture_edit

    root = tmp_path / "repo"
    test = root / retention_fixture.TEST
    test.parent.mkdir(parents=True)
    source = (b"import attr\n" + retention_fixture.CLASS_HEADER
              + b"\ndef test_original():\n    assert FakeConfig.basetemp is not None\n")
    original = source.replace(b"\n", b"\r\n")
    test.write_bytes(original)
    monkeypatch.setattr(retention_fixture, "BASE_SHA256", sha256(source).hexdigest())
    monkeypatch.setattr(repository_container, "docker_executable", lambda: "docker")
    copies = []

    def run(argv, **kwargs):
        mounts = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--mount"]
        if argv[-1].endswith("::test_original"):
            workspace_mount, test_mount = mounts
            assert workspace_mount.endswith(",target=/workspace,readonly")
            prefix, suffix = "type=bind,source=", ",target=/workspace/testing/test_tmpdir.py,readonly"
            assert test_mount.startswith(prefix) and test_mount.endswith(suffix)
            copy = Path(test_mount[len(prefix):-len(suffix)])
            assert not copy.is_relative_to(root)
            verify_fixture_edit(original, copy.read_bytes())
            copies.append(copy)
        else:
            assert len(mounts) == 1
        return SimpleNamespace(returncode=0, stdout="passed", stderr="")

    monkeypatch.setattr(repository_runtime.subprocess, "run", run)
    runner = repository_runtime.public_validation_runner(root, {
        "instance_id": retention_fixture.ISSUE, "kind": "feature", "package_root": ".", "python": sys.executable,
        "public_tests": ["testing/test_tmpdir.py"], "public_nodes": ["testing/test_tmpdir.py::test_original"],
        "docker_image": "local-image",
    }, tmp_path)
    assert runner("python -m pytest -q testing/test_tmpdir.py", root, 10) == (0, "passed")
    assert len(copies) == 1 and not copies[0].exists()
    assert test.read_bytes() == original
    test.write_bytes(original + b"\n")
    assert runner("python -m pytest -q testing/test_generated.py", root, 10) == (0, "passed")
    with pytest.raises(ValueError, match="Unexpected protected"):
        runner("python -m pytest -q testing/test_tmpdir.py", root, 10)


def test_contracted_pytest_node_targets_validate_the_file_path(tmp_path):
    from tools.executor import ToolCall

    root = tmp_path / "repo"
    root.mkdir()
    policy = WorkspacePolicy("src", False, (), ("testing",))
    spec = repository_spec(root, "Fix example", policy, {"kind": "fix", "variant": "candidate"})
    legitimate = ToolCall("one", "run_tests", {"paths": "testing/test_case.py::TestExample::test_case"})
    assert tool_guard(spec, None, legitimate) is None
    for path in ("../test_private.py::test_case", "-k.py::test_case", "testing::test_case", "test_case.py::"):
        rejected = ToolCall("invalid", "run_tests", {"paths": [path]})
        assert tool_guard(spec, None, rejected) is not None


def test_repository_suite_pins_a_different_image_for_each_selected_case(tmp_path, monkeypatch):
    from evals.dev_acceptance import repository_container

    first, second = "psf__requests-5087", "pytest-dev__pytest-11178"
    output = tmp_path / "report"
    monkeypatch.setattr(sys, "argv", [
        "repo_pilot", "--suite", "expanded", "--run", "--output", str(output),
        "--calibration-timeout", "120",
        "--docker-case-image", f"{first}=requests-image",
        "--docker-case-image", f"{second}=pytest-image",
    ])
    monkeypatch.setattr(repo_pilot, "load_candidates", lambda: [
        SimpleNamespace(instance_id=task) for task in (first, second)])
    monkeypatch.setattr(repository_container, "local_image_id", lambda image: "sha256:" + image)
    probes = []
    monkeypatch.setattr(repository_container, "boundary_probe", lambda folder, image: probes.append(image))
    monkeypatch.setattr(repo_pilot, "calibrated", lambda case, folder, *, docker_image, timeout: {
        "id": case.instance_id, "eligible": True, "docker_image_id": docker_image,
        "timeout_seconds": timeout,
    })
    monkeypatch.setattr(repo_pilot, "measure", lambda case, folder, timeout, **kwargs: {
        "agent": {"outcome": "done"}, "artifact_passed": True, "docker_image_id": kwargs["docker_image"],
    })
    with pytest.raises(SystemExit) as ended:
        repo_pilot.main()
    assert ended.value.code == 0
    report = json.loads((output / "results.json").read_text(encoding="utf-8"))
    assert probes == ["sha256:requests-image", "sha256:pytest-image"]
    assert report["configuration"]["docker_image_ids"] == dict(zip((first, second), probes))
    assert report["configuration"]["calibration_timeout_seconds"] == 120
    assert all(item["timeout_seconds"] == 120 for item in report["calibration"])
    assert [item["docker_image_id"] for item in report["tasks"]] == probes


def test_docker30_includes_original_cases_and_preserves_cohorts(tmp_path, monkeypatch):
    from evals.dev_acceptance import repository_container

    added = json.loads(repo_pilot.DOCKER_THIRTY.read_text(encoding="utf-8"))
    original = list(repo_pilot.DOCKER_TEN_IMAGES)
    assert len(added) == 20
    assert not set(original).intersection(added)
    candidates = {case.instance_id for case in repo_pilot.load_candidates()}
    assert candidates.issuperset(added)
    output = tmp_path / "report"
    monkeypatch.setattr(sys, "argv", ["repo_pilot", "--suite", "docker30", "--output", str(output)])
    monkeypatch.setattr(repo_pilot, "git_source_state", lambda root: {"commit": "a" * 40, "dirty": True})
    monkeypatch.setattr(repository_container, "local_image_id", lambda image: "sha256:" + image)
    monkeypatch.setattr(repository_container, "boundary_probe", lambda folder, image: None)
    monkeypatch.setattr(repo_pilot, "calibrated", lambda case, folder, *, docker_image, timeout: {
        "id": case.instance_id, "eligible": True, "docker_image_id": docker_image,
    })
    with pytest.raises(SystemExit) as ended:
        repo_pilot.main()
    assert ended.value.code == 0
    report = json.loads((output / "results.json").read_text(encoding="utf-8"))
    config = report["configuration"]
    assert config["git"] == {"commit": "a" * 40, "dirty": True}
    assert config["task_groups"] == {"original": original, "added": list(added)}
    assert [row["id"] for row in report["calibration"]] == [*original, *added]
    assert config["docker_image_ids"] == {
        case_id: "sha256:" + image for case_id, image in {
            **repo_pilot.DOCKER_TEN_IMAGES, **{case_id: row["image"] for case_id, row in added.items()},
        }.items()
    }
    assert report["mode"] == "offline" and report["tasks"] == []
    for row in added.values():
        kind, implementation, test_root, public_file, *selection = row["task"]
        assert implementation and test_root
        if kind == "test_generation":
            assert not public_file and not selection
        else:
            assert kind in {"fix", "feature"}
            assert public_file and selection and all(
                node.startswith(public_file + "::") for node in selection[0]
            )


def test_qualified_shards_partition_only_screened_cases(tmp_path, monkeypatch):
    from evals.dev_acceptance import repository_container
    from evals.local_bench.screen_repository_cases import publish

    old = "psf__requests-5087"
    manifest = tmp_path / "qualified.json"
    screen = tmp_path / "screen"
    screen.mkdir()
    for name in [old, "new__case-1", "new__case-2", "new__excluded"]:
        passed = name != "new__excluded"
        row = {"id": name, "eligible": passed, "public_ok": passed, "status": "passed" if passed else "timeout",
               "base_commit": "a"*40, "docker_image_id": "sha256:sample",
               "upstream_tests_sha256": "u", "reference_sha256": "r",
               "before": {"exit_code": 1, "counts": {"FAILED": 1}}, "reference": {"exit_code": 0, "counts": {"PASSED": 1}},
               "entry": {"image": "sample", "task": ["fix", "src", "tests", "tests/test_public.py"]}}
        (screen / (name + ".json")).write_text(json.dumps(row), encoding="utf-8")
    publish(screen, manifest)
    data = json.loads(manifest.read_bytes())
    assert data["screening"]["excluded"] == {"new__excluded": "timeout"}
    monkeypatch.setattr(repo_pilot, "QUALIFIED", manifest)
    monkeypatch.setattr(repo_pilot, "load_candidates", lambda **kw: [
        SimpleNamespace(instance_id=k, repo=k.rsplit("-", 1)[0]) for k in data["cases"]])
    monkeypatch.setattr(repository_container, "local_image_id", lambda img: "sha256:sample")
    monkeypatch.setattr(repository_container, "boundary_probe", lambda *args: None)
    monkeypatch.setattr(repo_pilot, "calibrated", lambda case, *a, **kw: {"id": case.instance_id, "eligible": True})
    measured = {}
    def fake_measure(case, *args, **kwargs):
        measured[case.instance_id] = kwargs.get("acceptance_timeout")
        return {"agent": {"outcome": "timeout"}, "workflow_done": False, "artifact_passed": True,
                "workflow": "fix", "grade": {"passed": True}}
    monkeypatch.setattr(repo_pilot, "measure", fake_measure)
    ids = []
    for shard in (1, 2):
        output = tmp_path / str(shard)
        options = ["--run", "--calibration-timeout", "120"] if shard == 1 else []
        monkeypatch.setattr(sys, "argv", ["repo_pilot", "--suite", "docker-qualified", *options,
                                          "--shard", f"{shard}/2", "--output", str(output)])
        with pytest.raises(SystemExit) as ended:
            repo_pilot.main()
        assert ended.value.code == 0
        report = json.loads((output / "results.json").read_bytes())
        assert report["complete"] and report["configuration"]["suite_manifest_sha256"]
        if shard == 1:
            assert measured == {old: None, "new__case-2": 120}
            assert report["summary"]["all"]["artifact_passed_without_workflow_done"] == 2
        else:
            assert report["mode"] == "offline" and not report["tasks"]
        ids.extend(r["id"] for r in report["calibration"])
    assert set(ids) == {old, "new__case-1", "new__case-2"} and len(ids) == 3


def test_qualified_summary_counts_grader_errors_and_unfinished_deliveries_separately():
    rows = [{"grade": {}, "workflow_done": False, "artifact_passed": True},
            {"grade": {}, "workflow_done": True, "artifact_passed": False},
            {"grade": {"measurement_error": "invalid checkout"}, "workflow_done": True, "artifact_passed": False}]
    assert repo_pilot.delivery_summary(rows) == {
        "runs": 3, "graded": 2, "grading_errors": 1, "workflow_done": 2, "artifact_passed": 1,
        "artifact_passed_without_workflow_done": 1, "workflow_done_without_artifact_pass": 1}


def test_report_save_retries_windows_replace_contention(tmp_path, monkeypatch):
    from evals.dev_acceptance import run

    destination = tmp_path / "results.json"
    destination.write_text('{"complete": false}', encoding="utf-8")
    original_replace = Path.replace
    attempts = []

    def replace(source, target):
        attempts.append(target)
        if len(attempts) == 1:
            error = PermissionError("report is open")
            error.winerror = 5
            raise error
        return original_replace(source, target)

    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(run.time, "sleep", lambda delay: None)
    run.save(destination, {"complete": True})
    assert attempts == [destination, destination]
    assert json.loads(destination.read_text(encoding="utf-8")) == {"complete": True}


@pytest.mark.parametrize("compare_sources", [False, True])
def test_paired_pilot_alternates_order_and_reuses_only_calibration(tmp_path, monkeypatch, compare_sources):
    from evals.dev_acceptance import repository_container

    ids = [repo_pilot.BUILD_TASK, "pytest-dev__pytest-9066", "pytest-dev__pytest-8365"]
    output = tmp_path / "paired"
    options = ["--closeout-reserve", "2", "15"]
    if compare_sources:
        package = tmp_path / "old" / "agent"
        package.mkdir(parents=True)
        for name in ("__init__.py", "create_agent.py", "contracts.py"):
            (package / name).write_text("# reference fixture\n", encoding="utf-8")
        (package / "tests").mkdir()
        (package / "tests" / "test_reference.py").touch()
        options = ["--reference-agent", str(package)]
    monkeypatch.setattr(sys, "argv", ["repo_pilot", "--suite", "docker30", "--run", "--with-build",
                                      "--timeout", "600", *options, "--output", str(output),
                                      *[arg for case in ids for arg in ("--task", case)]])
    monkeypatch.setattr(repo_pilot, "load_candidates", lambda: [SimpleNamespace(instance_id=case) for case in ids])
    monkeypatch.setattr(repository_container, "local_image_id", lambda image: "sha256:" + image)
    monkeypatch.setattr(repository_container, "boundary_probe", lambda *args: None)
    calibrated = []

    def calibrate(case, folder, **kwargs):
        calibrated.append(case.instance_id)
        return {"eligible": True}

    monkeypatch.setattr(repo_pilot, "calibrated", calibrate)
    monkeypatch.setattr(repo_pilot, "build_smoke", lambda *args: {"passed": True})
    runs = []

    def measure(case, folder, timeout, **kwargs):
        reserve = kwargs["closeout_reserve"]
        if compare_sources:
            package, digest = kwargs["agent_source"]
            arm = Path(package).parent.name
            assert reserve is None and len(digest) == 64
            assert not (Path(package) / "tests").exists()
            assert folder == output / case.instance_id / str(1 + len(runs) % 2)
        else:
            arm = reserve
            assert folder == output / case.instance_id / f"r{reserve}"
        runs.append((case.instance_id, arm))
        assert timeout == 600 and kwargs["variant"] == "candidate"
        assert kwargs["grader_dir"] == folder.parent / "grader"
        assert kwargs["with_build"] == (case.instance_id == ids[0])
        route = arm if case.instance_id == ids[1] else "same"
        return {"agent": {"outcome": "timeout", "requests": {"succeeded": int(case.instance_id != ids[2]),
                                                              "routes": [route]}},
                "artifact_passed": True, "workflow_done": False, "grade": {"passed": True}}

    monkeypatch.setattr(repo_pilot, "measure", measure)
    with pytest.raises(SystemExit) as ended:
        repo_pilot.main()
    assert ended.value.code == 0 and calibrated == ids
    report = json.loads((output / "results.json").read_text(encoding="utf-8"))
    order = ["reference", "current"] if compare_sources else [2, 15]
    assert runs == list(zip([case for case in ids for _ in range(2)], [*order, *reversed(order), *order]))
    if compare_sources:
        assert report["configuration"]["model_request_budget_seconds"] == 585
        assert [report["revision_pairs"][case]["status"] for case in ids] == [
            "comparable", "different_model_routes", "measurement_error"]
    else:
        assert [b["model_request_budget_seconds"] for b in report["configuration"]["budgets"]] == [598, 585]
        assert [r["directory"] for r in report["tasks"]] == [f"{case}/r{reserve}" for case, reserve in runs]


@pytest.mark.parametrize(("record", "slow_exit", "workflow_done"), [
    ("on_time", True, True),
    ("on_time", False, True),
    ("missing", True, False),
    ("late", True, False),
    ("late", False, False),
    ("wrong_attempt", True, False),
    ("missing_receipt", True, False),
])
@pytest.mark.parametrize("reserve", [None, 2])
def test_pilot_distinguishes_completed_workflow_from_slow_exit(
    tmp_path, monkeypatch, record, slow_exit, workflow_done, reserve,
):
    from evals.dev_acceptance import run

    case = SimpleNamespace(instance_id=repo_pilot.BUILD_TASK, problem_statement="Fix example.")
    monkeypatch.setattr(repo_pilot, "venv_python", lambda case: Path(sys.executable))
    monkeypatch.setattr(repo_pilot, "fresh_workspace", lambda *args: SimpleNamespace(
        repo_dir=tmp_path, package_root="."))
    process_finished = False

    def grade(*args):
        assert process_finished
        return {"passed": False}

    monkeypatch.setattr(repo_pilot, "grade_changes", grade)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr("os.killpg", lambda *args: None, raising=False)

    def worker(command, **kwargs):
        env = kwargs["env"]
        start = float(env["OPENCLAW_EVAL_TASK_STARTED"])
        deadline = start + 600
        assert float(env["OPENCLAW_EVAL_TASK_DEADLINE"]) == start + (598 if reserve == 2 else 585)
        attempt_id = env["OPENCLAW_EVAL_ATTEMPT_ID"]
        path = Path(command[-1])
        if record != "missing":
            run.save(path, {"attempt_id": attempt_id, "outcome": "done", "completion": {"outcome": "done"}})
            if record != "missing_receipt":
                run.save(path.with_suffix(".published.json"), {
                    "attempt_id": "old" if record == "wrong_attempt" else attempt_id,
                    "published_monotonic": deadline + 0.1 if record == "late" else deadline - 0.1,
                })

        def wait(timeout):
            nonlocal process_finished
            if slow_exit and timeout != 10:
                raise subprocess.TimeoutExpired(command, timeout)
            process_finished = True
            return proc.returncode

        proc = SimpleNamespace(pid=17, returncode=1 if slow_exit else 0, wait=wait)
        return proc

    monkeypatch.setattr(subprocess, "Popen", worker)
    row = repo_pilot.measure(case, tmp_path, 600, closeout_reserve=reserve)
    assert row["workflow_done"] is workflow_done
    assert row["artifact_passed"] is False
    assert row["worker_process"]["exit_timed_out"] is slow_exit
    assert row["worker_process"]["exit_code"] == (1 if slow_exit else 0)
    assert row["worker_process"]["reported_outcome"] == (None if record == "missing" else "done")
    assert row["worker_process"]["result_published_in_time"] is workflow_done
    assert row["agent"]["outcome"] == ("done" if workflow_done else "timeout")


def test_run_worker_preserves_real_publication_after_forced_exit(tmp_path, monkeypatch):
    from evals.dev_acceptance.run import run_worker

    real_popen = subprocess.Popen
    child = None
    program = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from evals.dev_acceptance.run import publish_worker_result\n"
        "publish_worker_result(Path(sys.argv[1]), {'outcome': 'done', 'completion': {'outcome': 'done'}})\n"
        "time.sleep(30)\n"
    )

    def launch_worker(command, *args, **kwargs):
        nonlocal child
        if "--worker" in command:
            command = [sys.executable, "-c", program, command[-1]]
            child = real_popen(command, *args, **kwargs)
            return child
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch_worker)
    if os.name == "nt":
        def kill_child(command, **kwargs):
            # The test worker has no descendants. Use its handle in restricted runners.
            assert child is not None and command == ["taskkill", "/PID", str(child.pid), "/T", "/F"]
            child.kill()

        monkeypatch.setattr(subprocess, "run", kill_child)
    agent, worker, _ = run_worker(tmp_path / "public.json", tmp_path / "agent.json", 5)
    assert agent["outcome"] == "done"
    assert worker["reported_outcome"] == "done"
    assert worker["exit_timed_out"] and worker["exit_code"] != 0
    assert worker["result_published_in_time"] and 0 <= worker["result_published_seconds"] < 5


@pytest.mark.parametrize("stderr,timeout_source", [
    ("timeout: sending signal KILL to command 'python'\n", "container"),
    ("/usr/bin/timeout: sending signal KILL to command 'python'\n", "container"),
    ("process killed by external signal\n", None),
])
def test_docker_calibration_distinguishes_deadline_from_kill(tmp_path, monkeypatch, stderr, timeout_source):
    from evals.dev_acceptance import repository_container
    from evals.local_bench import runner

    ws = SimpleNamespace(repo="pytest-dev/pytest", repo_dir=tmp_path, package_root="src")
    monkeypatch.setattr(repository_container, "docker_executable", lambda: "docker")
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=137, stdout="", stderr=stderr,
    ))
    result = runner.run_nodes(ws, Path(sys.executable), ["testing/test_sample.py::test_example"],
                              docker_image="image", probe_missing=False)
    assert result.exit_code == 137 and result.timed_out is (timeout_source is not None)
    assert result.as_dict()["timeout_source"] == timeout_source


@pytest.mark.parametrize("path", ["testing/test_regression.py", "src/test_regression.py"])
def test_test_generation_can_close_on_the_last_tool_batch(tmp_path, monkeypatch, path):
    from agent import create_agent

    runtime = create_agent._build_agent(tmp_path, tmp_path)
    policy = WorkspacePolicy("src", True, (), ("testing",))
    repository = {"kind": "test_generation", "variant": "candidate"}
    spec = repository_spec(tmp_path, "Write a regression test", policy, repository)
    runtime.goal.reset(spec.objective, spec)
    configure_repository_tools(runtime, spec)
    calls = [
        ("write", {"path": path, "content": "def test_regression():\n    assert 1 + 2 == 3\n"}),
        ("complete_task", {"step_id": 0, "artifacts": [path]}),
        ("goal_complete", {}),
    ]

    def model(**kwargs):
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": f"call-{index}", "function": {"name": name, "arguments": json.dumps(args)}}
            for index, (name, args) in enumerate(calls)
        ]}

    monkeypatch.setattr("agent.runtime.chat_node.call_llm", model)
    outcome, _ = runtime.flow.run(max_steps=2)
    if path.startswith("testing/"):
        assert outcome == "goal_done" and runtime.goal.outcome == "done"
        assert runtime.goal.progress.completed == [0] and (tmp_path / path).is_file()
    else:
        assert outcome == "max_steps" and runtime.goal.active
        assert runtime.goal.progress.completed == [] and not (tmp_path / path).exists()


@pytest.mark.parametrize(("destination", "assertion"), [
    ("Path('inspect_out.txt')", "True"),
    ("Path('inspect_out.txt')", "False"),
    ("tmp_path / 'inspect_out.txt'", "True"),
])
def test_repository_verification_reports_test_writes_outside_scope(tmp_path, destination, assertion):
    from agent.create_agent import _build_agent
    from evals.dev_acceptance.repository_runtime import public_validation_runner
    from tools.executor import ToolCall

    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "example.py").write_text("value = 1\n", encoding="utf-8")
    test_path = "tests/test_probe.py"
    (root / test_path).write_text(
        "from pathlib import Path\n\ndef test_probe(tmp_path):\n"
        f"    ({destination}).write_text('diagnostic', encoding='utf-8')\n"
        f"    assert {assertion}\n", encoding="utf-8",
    )
    policy = WorkspacePolicy("src", False, (test_path,), ("tests",))
    repository = {"kind": "fix", "variant": "candidate", "package_root": ".", "python": sys.executable,
                  "public_tests": [test_path]}
    spec = repository_spec(root, "Fix example", policy, repository)
    runtime = _build_agent(root, root)
    runtime.goal.reset(spec.objective, spec)
    configure_repository_tools(runtime, spec)
    runtime.context["public_validation_paths"] = (test_path,)
    runtime.context["public_validation_runner"] = public_validation_runner(root, repository, tmp_path)
    execute = runtime.executor.execute
    assert not execute(ToolCall("edit", "edit", {
        "path": "src/example.py", "old_text": "value = 1", "new_text": "value = 2",
    })).is_error
    assert execute(ToolCall("record", "complete_task", {
        "step_id": 0, "artifacts": ["src/example.py"],
    })).metadata["step_receipt"]

    result = execute(ToolCall("test", "run_tests", {}))
    assert result.metadata["tests_ran"] is True
    ledger = runtime.context["verify_ledger"]
    if destination.startswith("tmp_path"):
        assert result.metadata["test_ok"] is True
        assert "workspace_scope_violations" not in result.metadata
        assert ledger.workspace_evidence is not None
        assert not (root / "inspect_out.txt").exists()
    else:
        assert result.metadata["test_ok"] is False
        assert result.metadata["workspace_scope_violations"] == ["inspect_out.txt"]
        assert result.content.startswith("[scope]") and "inspect_out.txt" in result.content
        assert result.metadata["reopened_step"] == 0 and ledger.workspace_evidence is None
        assert (root / "inspect_out.txt").read_text(encoding="utf-8") == "diagnostic"


@pytest.mark.parametrize(("exit_code", "ordered_batch"), [(0, False), (3, False), (0, True)])
def test_registered_build_applies_only_to_current_verification(tmp_path, monkeypatch, exit_code, ordered_batch):
    from agent.create_agent import ToolCallNode, _build_agent
    from tools.executor import ToolCall
    from tools.execution.project_commands import ProjectBuild
    from evals.dev_acceptance import repository_runtime

    root = tmp_path / "repo"
    (root / "requests").mkdir(parents=True)
    (root / "requests" / "example.py").write_text("x = 1\n", encoding="utf-8")
    repository = {"kind": "fix", "variant": "candidate", "package_root": "", "python": sys.executable,
                  "build_profile": "requests-package"}
    spec = repository_spec(root, "Fix and build", WorkspacePolicy("requests", False, (), ("tests",)), repository)
    build = ProjectBuild((str(Path(sys.executable).resolve()), "-c", f"raise SystemExit({exit_code})"), ".", 5)
    monkeypatch.setattr(repository_runtime, "requests_package_build", lambda *args: build)
    runtime = _build_agent(root, root)
    runtime.goal.reset(spec.objective, spec)
    configure_repository_tools(runtime, spec, repository, tmp_path)
    ex = runtime.executor

    result = ex.execute(ToolCall("early", "run_project_command", {"operation": "build"}))
    assert result.is_error and result.metadata["error_kind"] == "mutation_blocked"
    assert "step_id=0 (bugfix)" in result.content and "verification step_id=1" in result.content
    assert "edit or write" in result.content and "complete_task(step_id=0, artifacts=" in result.content
    unchanged = ex.execute(ToolCall("unchanged", "complete_task", {
        "step_id": 0, "artifacts": ["requests/example.py"],
    }))
    assert "No changed artifact" in unchanged.content and runtime.goal.progress.index == 0
    assert not ex.execute(ToolCall("edit", "edit", {
        "path": "requests/example.py", "old_text": "x = 1", "new_text": "x = 2",
    })).is_error
    assert "scratch_check" not in ex.tool_map
    assert ex.execute(ToolCall("scratch", "scratch_check", {"code": "def test_probe(): pass"})).is_error
    before_receipt = ex.execute(ToolCall("before-receipt", "run_project_command", {"operation": "build"}))
    assert before_receipt.is_error and "complete_task(step_id=0, artifacts=" in before_receipt.content
    registration = {"step_id": 0, "artifacts": ["requests/example.py"]}
    runtime.context["public_validation_runner"] = (
        lambda command, cwd, timeout: (0, "1 passed in 0.01s" if " -m pytest " in command else "")
    )
    if ordered_batch:
        outcome, _ = ToolCallNode(runtime.context).exec({"tool_calls": [
            {"id": str(i), "function": {"name": name, "arguments": json.dumps(args)}}
            for i, (name, args) in enumerate([
                ("complete_task", registration), ("run_tests", {}), ("run_project_command", {"operation": "build"}),
            ])
        ]})
        assert outcome == "goal_done"
        assert runtime.goal.completion["trigger"] == "verified_plan"
        assert runtime.goal.completion["verification"]["build_passed"]
        assert runtime.goal.progress.completed == [0, 1]
        return
    receipt = ex.execute(ToolCall("record", "complete_task", registration))
    assert receipt.metadata["step_receipt"]
    assert ex.execute(ToolCall("install", "run_project_command", {"operation": "install"})).is_error
    assert ex.execute(ToolCall("extra", "run_project_command", {"operation": "build", "timeout": 6})).is_error
    result = ex.execute(ToolCall("build", "run_project_command", {"operation": "build"}))
    assert result.metadata["exit_code"] == exit_code
    assert result.metadata["build_ok"] is (exit_code == 0)
    if exit_code:
        assert result.metadata["reopened_step"] == 0 and runtime.goal.progress.completed == []
    else:
        (root / "requests" / "example.py").write_text("x = 3\n", encoding="utf-8")
        checked = ex.execute(ToolCall("test", "run_tests", {}))
        assert checked.metadata["test_ok"]
        stale = ex.execute(ToolCall("stale", "goal_complete", {}))
        assert "run_project_command" in stale.content and runtime.goal.active
        assert ex.execute(ToolCall("rebuild", "run_project_command", {"operation": "build"})).metadata["build_ok"]
        ex.execute(ToolCall("done", "goal_complete", {}))
        assert runtime.goal.outcome == "done" and runtime.goal.completion["verification"]["build_passed"]


@pytest.mark.parametrize("with_build", [False, True])
def test_requests_pilot_passes_public_behavior_and_regression_guidance_to_worker(tmp_path, monkeypatch, with_build):
    issue = "Original issue text, including the reproduction link."
    case = SimpleNamespace(instance_id=repo_pilot.BUILD_TASK, problem_statement=issue)
    monkeypatch.setattr(repo_pilot, "venv_python", lambda case: Path(sys.executable))
    monkeypatch.setattr(repo_pilot, "fresh_workspace", lambda *args: SimpleNamespace(
        repo_dir=tmp_path, package_root="."))
    monkeypatch.setattr(repo_pilot, "grade_changes", lambda *args: {"passed": False})

    def worker(command, **kwargs):
        public = json.loads(Path(command[-3]).read_text(encoding="utf-8"))
        assert public["max_steps_per_flow"] == 48
        guidance, issue_text = public["goal"].split("\n\n", 1)
        assert issue_text == issue
        repository = public["repository_workflow"]
        assert repository["public_nodes"] == repo_pilot.REQUESTS_PUBLIC_NODES
        if with_build:
            assert "second access on the same response should also raise" in guidance
            assert "check existing behavior" in guidance and "tests/test_lowlevel.py" in guidance
            assert "grader" not in guidance
            spec = repository_spec(tmp_path, public["goal"], WorkspacePolicy.from_dict(public["file_policy"]),
                                   repository)
            prompt = goal_message(SimpleNamespace(spec=spec, text=spec.objective))["content"]
            assert prompt.count("run_project_command(operation='build')") == 1
            batch = prompt.split("send one ordered tool batch:", 1)[1]
            assert batch.index("complete_task") < batch.index("run_tests({})") < batch.index("run_project_command")
        else:
            assert "separate grader checks additional upstream acceptance tests" in guidance
            assert "build_profile" not in repository
        return SimpleNamespace(wait=lambda **kwargs: 0, returncode=0)

    monkeypatch.setattr(repo_pilot.subprocess, "Popen", worker)
    repo_pilot.measure(case, tmp_path, 300, with_build=with_build, max_steps=48)


@pytest.mark.parametrize("suite", ["pilot", "expanded"])
def test_pilot_runs_selected_suite_with_build_for_requests_only(tmp_path, monkeypatch, suite):
    tasks = list(repo_pilot.TASKS)
    calibrations = []
    attempts = []
    output = tmp_path / "report"
    argv = ["repo_pilot", "--output", str(output), "--run", "--with-build", "--suite", suite]
    max_steps = 30
    if suite == "expanded":
        tasks.extend(repo_pilot.EXPANDED_CASES)
        argv.extend(["--max-steps", "48"])
        max_steps = 48
    else:
        for task in tasks:
            argv.extend(["--task", task])
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(repo_pilot, "load_candidates", lambda: [SimpleNamespace(instance_id=task) for task in tasks])
    monkeypatch.setattr(repo_pilot, "calibrated", lambda case, folder, *, timeout: {
        "id": case.instance_id, "eligible": True,
    })

    def build_smoke(case, folder, report):
        calibrations.append(case.instance_id)
        return {"passed": True}

    def measure(case, folder, timeout, *, task, variant, with_build, max_steps, grader_dir, closeout_reserve):
        assert grader_dir == folder / "grader" and closeout_reserve is None
        assert max_steps == (48 if suite == "expanded" else 30)
        attempts.append((case.instance_id, timeout, with_build, task[0]))
        return {"agent": {"outcome": "done"}, "artifact_passed": True}

    monkeypatch.setattr(repo_pilot, "build_smoke", build_smoke)
    monkeypatch.setattr(repo_pilot, "measure", measure)
    with pytest.raises(SystemExit) as ended:
        repo_pilot.main()
    assert ended.value.code == 0
    assert calibrations == [repo_pilot.BUILD_TASK]
    assert [(task, timeout, build) for task, timeout, build, _ in attempts] == [
        (task, 300, task == repo_pilot.BUILD_TASK) for task in tasks
    ]
    assert sorted(workflow for _, _, _, workflow in attempts) == [
        workflow for workflow in ("feature", "fix", "test_generation") for _ in range(len(tasks) // 3)
    ]
    report = json.loads((output / "results.json").read_text(encoding="utf-8"))
    assert report["complete"] and [row["id"] for row in report["tasks"]] == tasks
    assert report["configuration"]["max_steps_per_flow"] == max_steps
    assert report["configuration"]["timeout_seconds"] == 300


def test_paired_run_resumes_without_repeating_finished_attempts(tmp_path, monkeypatch):
    tasks = repo_compare.TASKS
    pairs = list(repo_compare.schedule(tasks, 3))
    for task in tasks:
        orders = [row["order"][0] for row in pairs if row["id"] == task]
        assert orders[0] == orders[2] != orders[1]
    config = {"live": True, "pairs": pairs, "timeout": 300}
    monkeypatch.setattr(repo_compare, "load_candidates", lambda: [
        SimpleNamespace(instance_id=task) for task in tasks])
    monkeypatch.setattr(repo_compare, "calibrated", lambda case, folder: {"eligible": True})
    called = []

    def measure(case, folder, timeout, *, task, variant, grader_dir):
        called.append((case.instance_id, variant))
        return {"artifact_passed": variant == "candidate", "workflow_done": False, "grade": {},
                "agent": {"outcome": "timeout", "settings": {"model": "example"}, "requests": {
                    "started": 1, "routes": [["test", "example"]], "completed_request_seconds": 1}}}

    monkeypatch.setattr(repo_compare, "measure", measure)
    assert repo_compare.run_experiment(tmp_path, config, tasks, resume=False) == 0
    assert repo_compare.run_experiment(tmp_path, config, tasks, resume=True) == 0
    assert called == [(pair["id"], variant) for pair in pairs for variant in pair["order"]]
    report = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert report["summary"]["all"]["pairs"] == 9
    assert report["summary"]["all"]["unique_tasks"] == 3
    assert report["summary"]["all"]["artifact_passed"]["candidate_only"] == 9
