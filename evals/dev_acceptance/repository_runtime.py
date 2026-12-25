"""Worker-side repository contract construction. Contains no private benchmark material."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess

from agent.goal_resolver import GoalSpec
from agent.contracts import REPOSITORY_EVAL_SOURCES, requires_project_build
from intent.taxonomy import IntentTask, TaskPlan


def implementation_review(runtime, files):
    """Install the public draft after baseline capture and return the actual first-turn feedback."""
    from agent.contracts import requires_paired_tests
    from tools.executor import ToolCall

    spec = runtime.goal.spec
    if spec.acceptance != "tests" or not isinstance(files, dict) or not files:
        raise ValueError("Expected a public implementation and test review")
    root = Path(spec.workspace_root)
    digests = {}
    for index, (path, content) in enumerate(files.items()):
        result = runtime.executor.execute(ToolCall(f"seed-write-{index}", "write", dict(path=path, content=content)))
        if result.is_error:
            raise RuntimeError(result.content)
        digests[path] = hashlib.sha256((root / path).read_bytes()).hexdigest()
    run = runtime.executor.execute(ToolCall("seed-tests", "run_tests", {}))
    pair = run.metadata.get("paired_tests", {}).get("verdict")
    expected = "passes_both" if requires_paired_tests(spec) else None
    if (run.is_error or not run.metadata.get("test_ok") or pair != expected
            or not runtime.goal.active or runtime.goal.progress.index != 0):
        raise RuntimeError("Unexpected initial review state: " + run.content)
    nodes = {}
    for command in run.metadata["verification"]["commands"]:
        for item in (command.get("pytest") or {}).get("items", []):
            nodes[item["nodeid"]] = item["phases"]
    feedback = {"files": digests, "pytest_nodes": nodes, "pair": pair, "step": 0, "run_tests": run.content}
    if "public_reproduction" in run.metadata:
        feedback["public_reproduction"] = run.metadata["public_reproduction"]
    return feedback


def seed_feedback(runtime, tests, *, submit=True):
    """Recreate a public submission through the same file, test and delivery tools used in a live turn."""
    from tools.executor import ToolCall

    if runtime.goal.spec.acceptance != "buggy_regression" or not isinstance(tests, dict) or not tests:
        raise ValueError("Expected an isolated regression contract and test files")

    def call(name, **args):
        result = runtime.executor.execute(ToolCall("seed-" + name, name, args))
        if result.is_error:
            raise RuntimeError(result.content)
        return result

    for name, source in tests.items():
        call("write", path=name, content=source)
    run = call("run_tests", paths=json.dumps(list(tests)))
    feedback = {"paths": list(tests), "observation": run.metadata["buggy_regression"], "run_tests": run.content,
                "output_hints": run.metadata.get("test_output_hints", [])}
    if runtime.context.get("behavior_profile"):
        from tools.verification.behavior_review import receipt_inventory
        inventory = receipt_inventory(run.metadata)
        runtime.goal.progress.behavior_baseline = {**inventory, "files": [Path(p).as_posix() for p in tests]}
        feedback["behavior_inventory"] = inventory
    if submit:
        receipt = call("complete_task", step_id=0, artifacts=list(tests))
        feedback.update(complete_task=receipt.content, submitted=bool(receipt.metadata.get("step_receipt")))
    return feedback


def repository_spec(workspace, objective, policy, repository):
    kind = repository["kind"]
    observe = repository.get("observe_regression", False)
    if type(observe) is not bool or (observe and (kind != "test_generation" or not repository.get("docker_image")
                                                  or repository.get("variant") != "candidate")):
        raise ValueError("Regression execution requires an isolated candidate test-generation workspace.")
    build_profile = repository.get("build_profile")
    profile = repository.get("behavior_profile")
    required = repository.get("required_behaviors", [])
    if (profile not in (None, "pytest-dynamic-xfail") or (profile and not observe)
            or not isinstance(required, list) or any(not isinstance(k, str) for k in required)
            or (required and not profile)):
        raise ValueError("Unsupported public behavior contract")
    if build_profile is not None and (build_profile != "requests-package" or kind != "fix"
                                      or repository.get("variant") != "candidate"):
        raise ValueError("Unsupported project build profile.")
    if repository.get("docker_image") and repository.get("variant") != "candidate":
        raise ValueError("Isolated verification requires the candidate workflow.")
    paired = repository.get("require_regression_tests", False)
    reproduction = repository.get("public_reproduction")
    if reproduction is not None:
        from .delivery_examples import RETENTION
        from .public_reproduction import PROFILES
        if (not isinstance(reproduction, str) or reproduction not in PROFILES
                or kind != ("feature" if reproduction == RETENTION else "fix")
                or not repository.get("docker_image") or repository.get("variant") != "candidate"):
            raise ValueError("Public reproduction requires a registered example matching the isolated task kind.")
    if type(paired) is not bool or (paired and (kind not in ("fix", "feature") or not repository.get("docker_image")
                                                or not policy.test_roots)):
        raise ValueError("Paired tests require an isolated implementation task with test roots.")
    if kind == "test_generation":
        tasks = (IntentTask("write", "create", workflow="test_generation"),)
        acceptance = "buggy_regression" if observe else "none"
        writes = policy.test_roots
    else:
        action, operation = ("fix", "modify") if kind == "fix" else ("write", "create")
        tasks = (IntentTask(action, operation, workflow="bugfix" if kind == "fix" else "feature"),
                 IntentTask("test", "run", workflow="verification", depends_on=(0,),
                            constraints=(("project_build",) if build_profile else ())
                            + (("paired_tests",) if paired else ())
                            + (("public_repro:" + reproduction,) if reproduction else ())))
        acceptance = "tests"
        writes = (policy.implementation, *policy.test_roots)
    source = "repository-pilot" if repository.get("variant") != "candidate" else "repository-pilot-candidate"
    return GoalSpec(objective, tasks[0].action, workspace, operation=tasks[0].operation,
                    acceptance=acceptance, source=source,
                    plan=TaskPlan(tasks, source="repository-pilot"),
                    write_scope=writes, file_policy=policy, required_behaviors=tuple(dict.fromkeys(required)))


def configure_repository_tools(runtime, spec, repository=None, metadata_dir=None):
    if spec.source not in REPOSITORY_EVAL_SOURCES:
        return
    candidate = spec.source == "repository-pilot-candidate"
    show_hint = (repository or {}).get("show_submission_hint", True)
    if type(show_hint) is not bool:
        raise ValueError("Expected a boolean submission hint setting")
    runtime.context["show_submission_hint"] = show_hint
    if spec.plan and any(c.startswith("public_repro:") for c in spec.plan.tasks[-1].constraints):
        from agent.contracts import public_reproduction_profile
        from .public_reproduction import reproduction_runner
        if metadata_dir is None or public_reproduction_profile(spec) != (repository or {}).get("public_reproduction"):
            raise ValueError("Public reproduction configuration differs from the task contract")
        runtime.context["public_reproduction_runner"] = reproduction_runner(runtime, spec, repository, metadata_dir)
        runtime.context["verify_ledger"].public_reproduction = None
    if spec.plan and "paired_tests" in spec.plan.tasks[-1].constraints:
        from agent.contracts import requires_paired_tests
        from .paired_tests import paired_test_runner
        if metadata_dir is None or not requires_paired_tests(spec) or not (repository or {}).get("require_regression_tests"):
            raise ValueError("Paired verification needs a trusted task directory and repository configuration.")
        runtime.context["paired_test_runner"] = paired_test_runner(runtime, spec, repository, metadata_dir)
        runtime.context["verify_ledger"].paired_tests = None
    runtime.context["behavior_profile"] = (repository or {}).get("behavior_profile")
    if candidate:
        allowed = {"read", "grep", "find", "ls", "write", "complete_task", "goal_complete", "calculate", "edit"}
        if spec.acceptance in ("tests", "buggy_regression"):
            allowed.add("run_tests")
    else:
        allowed = {tool.name for tool in runtime.executor.tools} - {"scratch_check"}
    if requires_project_build(spec):
        from tools.execution.project_commands import make_run_project_command_tool
        from tools.verification.verification_cache import runtime_excludes

        if repository is None or repository.get("build_profile") != "requests-package" or metadata_dir is None:
            raise ValueError("Missing trusted project build configuration.")
        workspace = Path(spec.workspace_root)
        metadata = Path(metadata_dir).resolve()
        env = test_environment(workspace, repository["package_root"])
        docker_image = repository.get("docker_image")
        if docker_image:
            build = requests_package_build(workspace, metadata, repository["python"], docker_image=docker_image)
        else:
            build = requests_package_build(workspace, metadata, repository["python"])

        def execution_build():
            from core.request_budget import closeout_command_timeout
            timeout = closeout_command_timeout(build.timeout, runtime.context.get("active_closeout_deadline"))
            if timeout == build.timeout:
                return build
            return requests_package_build(workspace, metadata, repository["python"], docker_image=docker_image,
                                          timeout=timeout)

        tool = make_run_project_command_tool(
            build, runtime.goal, runtime.context["verify_ledger"], root=workspace,
            env=env,
            exclusions=lambda: runtime_excludes(runtime.context, runtime.memory_manager),
            execution_build=execution_build,
        )
        runtime.context["bounded_public_build"] = True
        allowed.add(tool.name)
        runtime.executor.tools[:] = [existing for existing in runtime.executor.tools if existing.name != tool.name]
        runtime.executor.tools.append(tool)
    removed = {tool.name for tool in runtime.executor.tools if tool.name not in allowed}
    runtime.executor.tools[:] = [tool for tool in runtime.executor.tools if tool.name in allowed]
    runtime.executor.tool_map = {tool.name: tool for tool in runtime.executor.tools}
    if spec.acceptance == "buggy_regression":
        run = runtime.executor.tool_map["run_tests"]
        run.description = "Execute the named generated test files on the known buggy checkout and inspect test-body failures."
        run.parameters = {**run.parameters, "required": ["paths"], "properties": {
            **run.parameters["properties"], "paths": {"type": "string", "description": "Space-separated generated test file paths."}}}
        runtime.executor.tool_map["complete_task"].description = (
            "Submit all changed regression tests after observing a test-body failure on the buggy checkout.")
        runtime.executor.tool_map["goal_complete"].description = (
            "Finish once the regression tests are submitted and their buggy-checkout observation is current. "
            "To report a blocker, supply status='blocked' and a reason.")
    runtime.context["tools"] = [tool.to_llm_format() for tool in runtime.executor.tools]
    runtime.context["tools_dropped"] = sorted(removed.union(runtime.context.get("tools_dropped", ())))
    if not candidate:
        return
    runtime.context["tool_profile"] = "repository"
    runtime.system_prompt = (
        f"You are a coding agent working in {spec.workspace_root}. Use repository-relative paths. "
        "Use read, grep, find and ls to inspect the relevant files. Batch independent reads. "
        "Make narrowly scoped changes and use the goal's completion procedure."
    )
    runtime.context["system_prompt"] = runtime.system_prompt


def requests_package_build(workspace, metadata_dir, python, *, docker_image=None, timeout=45):
    from tools.execution.project_commands import ProjectBuild

    output = (metadata_dir / "package-build").resolve()
    if output.is_relative_to(workspace.resolve()):
        raise ValueError("Package outputs must be outside the source workspace.")
    output.mkdir(parents=True, exist_ok=True)
    if docker_image:
        from .repository_container import command

        args = ["setup.py", "egg_info", "--egg-base", "../build", "build",
                "--build-base", "../build/build", "--force"]
        return ProjectBuild(tuple(command(workspace, docker_image, args, min(40, timeout - 2), build_dir=output)),
                            ".", timeout)
    relative = Path(os.path.relpath(output, workspace)).as_posix()
    return ProjectBuild(
        (str(Path(python).resolve()), "setup.py", "egg_info", "--egg-base", relative,
         "build", "--build-base", f"{relative}/build", "--force"),
        cwd=".", timeout=timeout,
    )


def test_environment(workspace, package_root):
    names = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP",
             "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}
    env = {k: v for k, v in os.environ.items() if k.upper() in names}
    env.update(PYTHONPATH=str(Path(workspace) / package_root), PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               NO_PROXY="localhost,127.0.0.1,::1")
    env.update({key: "http://127.0.0.1:9" for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")})
    return env


def public_validation_runner(workspace, repository, metadata_dir, *, failure_locations=False):
    workspace = Path(workspace).resolve()
    env = test_environment(workspace, repository["package_root"])
    docker_image = repository.get("docker_image")
    config = metadata_dir / "public-pytest.ini"
    for name, marker in (("pytest.ini", ""), ("pyproject.toml", "[tool.pytest.ini_options]"),
                         ("tox.ini", "[pytest]"), ("setup.cfg", "[tool:pytest]")):
        candidate = workspace / name
        if candidate.is_file() and (not marker or marker in candidate.read_text(encoding="utf-8")):
            config = candidate
            break
    else:
        config.write_text("[pytest]\n", encoding="utf-8")

    def run(command, cwd, timeout):
        from tools.verification.pytest_capture import command_result, instrument
        from .retention_fixture import public_test_copy

        argv = shlex.split(command)
        if argv[:3] not in (["python", "-m", "pytest"], ["python", "-m", "compileall"]):
            raise ValueError("repository pilot allows Python verification commands")
        argv[0] = repository["python"]
        if argv[2] == "pytest":
            public_paths = repository["public_tests"]
            if repository.get("public_nodes") and argv[-len(public_paths):] == public_paths:
                argv[-len(public_paths):] = repository["public_nodes"]
            if not docker_image:
                argv[3:3] = ["-p", "no:cacheprovider", "-c", str(config), "--rootdir", str(workspace),
                             "--confcutdir", str(workspace)]
        if docker_image:
            from .repository_container import command as docker_command

            for index, arg in enumerate(argv[3:], 3):
                if not arg.startswith("-"):
                    path, separator, node = arg.partition("::")
                    relative = (workspace / path).resolve().relative_to(workspace).as_posix()
                    argv[index] = relative + separator + node
            if argv[2] == "pytest":
                argv[3:3] = ["-p", "no:cacheprovider", "--rootdir", "/workspace", "--confcutdir", "/workspace"]
        targets = argv[3:]
        marker = None
        if argv[2] == "pytest":
            argv, marker = instrument(argv, behavior_profile=repository.get("behavior_profile"),
                                      failure_locations=failure_locations)
        with public_test_copy(workspace, repository, metadata_dir, targets) as copy:
            if docker_image:
                argv = docker_command(workspace, docker_image, argv[1:], max(1, int(timeout) - 2),
                                      package_root=repository["package_root"], test_copy=copy)
            result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=timeout)
        return command_result(result, marker)

    return run
