"""Run calibrated original-repository cases for the current agent workflow."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from evals.dev_acceptance.run import DEFAULT_EVAL_MAX_STEPS, ROOT, load_dict, run_worker, save, worker_budget
from evals.dev_acceptance.agent_source import freeze_package, git_source_state
from evals.dev_acceptance.repository_runtime import test_environment
from core.request_budget import summarize_requests
from tools.git_boundary import clean_git_env, initialize_public_repo
from tools.workspace_policy import WorkspacePolicy
from tools.verification.regression_evidence import paired_observation

from .data import CLONE_NAME, load_candidates
from .envs import venv_python
from .regression_report import comparison_fields, publish_comparison
from .fetch import _WORK, Workspace, _bootstrap, _git_archive_extract, _read_instance_text, apply_patch
from .runner import run_nodes, _pytest_config_args

TASKS = {
    "psf__requests-5087": ("fix", "requests", "tests", "tests/test_hooks.py"),
    "pallets__flask-4992": ("feature", "src/flask", "tests", "tests/test_config.py"),
    "pytest-dev__pytest-7490": ("test_generation", "src", "testing", ""),
}
HOLDOUT = Path(__file__).with_name("repo_holdout.json")
DOCKER_THIRTY = Path(__file__).with_name("repo_docker30.json")
QUALIFIED = Path(__file__).with_name("repo_docker_qualified.json")
EXPANDED_CASES = (
    "pallets__flask-4169",
    "pytest-dev__pytest-8033",
    "pallets__flask-4160",
    "pytest-dev__pytest-7939",
    "pallets__flask-4045",
    "pytest-dev__pytest-11178",
)
DOCKER_TEN_IMAGES = {
    "psf__requests-5087": "openclaw-requests-eval:3.9.25",
    "pallets__flask-4992": "openclaw-flask-4992-eval:3.11",
    "pytest-dev__pytest-8033": "openclaw-pytest-8033-eval:3.9",
    "pytest-dev__pytest-7490": "openclaw-pytest-7490-eval:3.9",
    "pytest-dev__pytest-11178": "openclaw-pytest-11178-eval:3.9",
    "pallets__flask-4169": "openclaw-flask-2.0-eval:3.9",
    "pallets__flask-4160": "openclaw-flask-2.0-eval:3.9",
    "pytest-dev__pytest-7939": "openclaw-pytest-8033-eval:3.9",
    "pallets__flask-4045": "openclaw-flask-2.0-eval:3.9",
    "pytest-dev__pytest-7571": "openclaw-pytest-7490-eval:3.9",
}
DENY_NETWORK = {key: "http://127.0.0.1:9" for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
REQUESTS_PUBLIC_NODES = [
    "tests/test_lowlevel.py::test_chunked_upload",
    "tests/test_lowlevel.py::test_fragment_not_sent_with_request",
    "tests/test_lowlevel.py::test_fragment_update_on_redirect",
]
BUILD_TASK = "psf__requests-5087"
BUILD_PROFILE = "requests-package"
DEFAULT_CALIBRATION_TIMEOUT = 60


def fresh_workspace(case, root, private):
    clone = _WORK / "repos" / CLONE_NAME[case.repo]
    subprocess.run(["git", "-C", str(clone), "cat-file", "-e", case.base_commit + "^{commit}"],
                   check=True, capture_output=True, env=clean_git_env(), timeout=10)
    root.mkdir(parents=True)
    _git_archive_extract(clone, case.base_commit, root)
    _bootstrap(case.repo, root, case.version)
    initialize_public_repo(root)
    return Workspace(case.instance_id, case.repo, case.version, root, private)


def acceptance(case, workspace, python, *, docker_image=None, timeout=DEFAULT_CALIBRATION_TIMEOUT):
    targets = list(dict.fromkeys([*case.fail_to_pass, *case.pass_to_pass]))
    # The old pytest dataset includes truncated parameter IDs. Collect its
    # files and match the reported case IDs.
    result = run_nodes(workspace, python, targets, timeout=timeout, extra_env=DENY_NETWORK, probe_missing=False,
                       exact_nodes=case.repo != "pytest-dev/pytest",
                       base_env=test_environment(workspace.repo_dir, workspace.package_root), docker_image=docker_image)
    return result, {
        **result.as_dict(), "target": {n: result.matched[n] for n in case.fail_to_pass},
        "regression": {n: result.matched[n] for n in case.pass_to_pass},
    }


def calibrated(case, folder, *, docker_image=None, timeout=DEFAULT_CALIBRATION_TIMEOUT, baseline_workspace=None):
    if baseline_workspace is not None and (
        not docker_image or baseline_workspace.instance_id != case.instance_id
        or baseline_workspace.grader_dir != folder / "grader"
    ):
        raise ValueError("A shared calibration checkout needs the same case, grader directory and read-only Docker trials")
    python = venv_python(case).resolve()
    if not docker_image:
        version = subprocess.check_output([str(python), "--version"], text=True, timeout=10).strip()
    private = folder / "grader"
    private.mkdir(parents=True)
    source = _read_instance_text(case.instance_id)
    for name, key in (("upstream-tests.patch", "test_patch"), ("reference.patch", "patch")):
        (private / name).write_bytes(source[key].encode("utf-8"))
    evidence = {}
    for label in ("before", "reference"):
        ws = baseline_workspace or fresh_workspace(case, folder / label / "workspace", private)
        if docker_image and label == "before":
            from evals.dev_acceptance.repository_container import command

            version = subprocess.check_output(command(ws.repo_dir, docker_image, ["--version"], 15),
                                              text=True, timeout=20).strip()
        if baseline_workspace is None or label == "before":
            apply_patch(ws, "upstream-tests.patch")
        if label == "reference":
            apply_patch(ws, "reference.patch")
        _, evidence[label] = acceptance(case, ws, python, docker_image=docker_image, timeout=timeout)
    before, ref = evidence["before"], evidence["reference"]
    timed_out_stages = [stage for stage, trial in evidence.items() if trial["timed_out"]]
    eligible = (not timed_out_stages and before["exit_code"] == 1 and ref["exit_code"] == 0
                and all(s == "FAILED" for s in before["target"].values())
                and all(s == "PASSED" for s in ref["target"].values())
                and all(s == "PASSED" and ref["regression"][n] == "PASSED"
                        for n, s in before["regression"].items()))
    result = {"id": case.instance_id, "base_commit": case.base_commit, "python": version,
              "interpreter": str(python), "eligible": eligible,
              "status": "timeout" if timed_out_stages else "passed" if eligible else "ineligible",
              "timeout_seconds": timeout, "timed_out_stages": timed_out_stages,
              "environment_lock_sha256": hashlib.sha256(
                  (python.parent.parent / "requirements.lock.txt").read_bytes()).hexdigest(),
              "upstream_tests_sha256": hashlib.sha256((private / "upstream-tests.patch").read_bytes()).hexdigest(),
              "reference_sha256": hashlib.sha256((private / "reference.patch").read_bytes()).hexdigest(),
              **evidence}
    if docker_image:
        result["docker_image_id"] = docker_image
    save(folder / "calibration.json", result)
    return result


def manifest(root):
    entries = {}
    for folder, dirs, files in os.walk(root):
        current = Path(folder)
        dirs[:] = [name for name in dirs if name not in (".git", "__pycache__", ".pytest_cache")
                   and (current != root or name not in ("memory", "_scratch"))]
        if any((current / name).is_symlink() or (current / name).is_junction() for name in dirs):
            raise ValueError("workspace contains a linked directory")
        for name in files:
            path = current / name
            if path.is_symlink():
                raise ValueError("workspace contains a linked file")
            entries[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return entries


def generated_test_trial(ws, python, paths, report_path, *, docker_image=None):
    plugin = ROOT / "evals/dev_acceptance/pytest_evidence.py"
    bootstrap = (
        "import json,runpy,sys; from pathlib import Path; "
        "e=runpy.run_path(sys.argv[1])['Evidence'](Path.cwd(),failure_locations=True); import pytest; "
        "code=pytest.main(sys.argv[3:],plugins=[e]); "
        "Path(sys.argv[2]).write_text(json.dumps({'items':list(e.items.values()),"
        "'collection_errors':e.collection_errors}),encoding='utf-8'); raise SystemExit(code)"
    )
    evidence_prefix = "OPENCLAW_GRADER_EVIDENCE="
    if docker_image:
        from evals.dev_acceptance.repository_container import command as docker_command

        container_bootstrap = (ROOT / "tools/verification/pytest_observer.py").read_text(encoding="utf-8") + (
            "\nimport sys\n"
            "import pytest\n"
            "evidence = Evidence(Path.cwd(), failure_locations=True)\n"
            "code = pytest.main(sys.argv[1:], plugins=[evidence])\n"
            "report = {'items': list(evidence.items.values()), 'collection_errors': evidence.collection_errors}\n"
            f"print({evidence_prefix!r} + json.dumps(report))\n"
            "raise SystemExit(code)\n"
        )
        command = docker_command(ws.repo_dir, docker_image, [
            "-c", container_bootstrap, "-q", "-p", "no:cacheprovider",
            "--rootdir", "/workspace", "--confcutdir", "/workspace", *paths,
        ], 55, package_root=ws.package_root)
    else:
        report_path.unlink(missing_ok=True)  # A crashed retry must not inherit an older execution.
        command = [str(python), "-c", bootstrap, str(plugin), str(report_path), "-q", "-p", "no:cacheprovider",
                   "--confcutdir", str(ws.repo_dir), *_pytest_config_args(ws), *paths]
    try:
        result = subprocess.run(command, cwd=ws.repo_dir, env=test_environment(ws.repo_dir, ws.package_root),
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except subprocess.TimeoutExpired:
        return {"exit_code": -1, "timed_out": True, "infrastructure_errors": True, "items": []}
    if docker_image:
        evidence = {}
        lines = result.stdout.splitlines()
        if lines and lines[-1].startswith(evidence_prefix):
            try:
                evidence = json.loads(lines[-1][len(evidence_prefix):])
            except json.JSONDecodeError:
                pass
            else:
                if not isinstance(evidence, dict):
                    evidence = {}
                save(report_path, evidence)
    else:
        evidence = load_dict(report_path)
    items = evidence.get("items", [])
    bad = not evidence or bool(evidence.get("collection_errors")) or any(
        item["phases"].get(phase, {}).get("outcome") == "failed"
        for item in items for phase in ("setup", "teardown"))
    return {"exit_code": result.returncode, "infrastructure_errors": bad, "items": items,
            "collection_errors": evidence.get("collection_errors", []),
            "output": (result.stdout + result.stderr)[-6000:]}


def grade_changes(case, ws, before, policy, folder, python, *, docker_image=None, acceptance_timeout=DEFAULT_CALIBRATION_TIMEOUT):
    after = manifest(ws.repo_dir)
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    violations = [name for name in changed if name not in after or not policy.allows_write(Path(name))]
    if violations:
        grade = {"passed": False, "scope_violations": violations, "changed": changed}
        return publish_comparison(grade, folder) if policy.tests_only else grade
    if not changed:
        grade = {"passed": False, "scope_violations": [], "reason": "no changed files"}
        return publish_comparison(grade, folder) if policy.tests_only else grade
    trials = {}
    labels = ("buggy", "fixed") if policy.tests_only else ("submission",)
    for label in labels:
        target = fresh_workspace(case, folder / label / "workspace", ws.grader_dir)
        for name in changed:
            path = target.repo_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ws.repo_dir / name).read_bytes())
        if policy.tests_only:
            if label == "fixed":
                apply_patch(target, "reference.patch")
            trials[label] = generated_test_trial(target, python, changed, folder / f"{label}.json",
                                                docker_image=docker_image)
        else:
            apply_patch(target, "upstream-tests.patch")
            _, trials[label] = acceptance(case, target, python, docker_image=docker_image, timeout=acceptance_timeout)
    if policy.tests_only:
        pair = paired_observation(trials["buggy"], trials["fixed"], changed)
        passed = pair["status"] in ("assertion_failed_then_passed", "exception_then_passed")
        grade = {"passed": passed, "scope_violations": [], "changed": changed, "trials": trials,
                "reproduced": sorted(pair["failures"]) if passed else [],
                "differential": pair, "grading_rule": "paired-pytest-v2"}
        return publish_comparison(grade, folder)
    result = trials["submission"]
    passed = result["exit_code"] == 0 and all(
        value == "PASSED" for group in ("target", "regression") for value in result[group].values())
    return {"passed": passed, "scope_violations": [], "changed": changed, "trials": trials, "reproduced": []}


def build_smoke(case, folder, calibration):
    """Exercise the repository workflow using the reference implementation offline."""
    from copy import deepcopy
    from itertools import count
    from agent.create_agent import ToolCallNode, _build_agent
    from evals.dev_acceptance.repository_runtime import (
        configure_repository_tools, public_validation_runner, repository_spec,
    )
    from tools.executor import ToolCall

    meta = folder / "build-smoke"
    workspace = fresh_workspace(case, meta / "workspace", folder / "grader")
    root = workspace.repo_dir
    before = manifest(root)
    policy = WorkspacePolicy("requests", False, tuple(n for n in before if Path(n).is_relative_to("tests")), ("tests",))
    repository = {
        "kind": "fix", "variant": "candidate", "package_root": workspace.package_root,
        "python": calibration["interpreter"], "public_tests": ["tests/test_lowlevel.py"],
        "public_nodes": REQUESTS_PUBLIC_NODES, "build_profile": BUILD_PROFILE,
    }
    if docker_image := calibration.get("docker_image_id"):
        repository["docker_image"] = docker_image
    spec = repository_spec(root, "Fix response content and build the Requests package.", policy, repository)
    runtime = _build_agent(root, root)
    runtime.goal.reset(spec.objective, spec)
    configure_repository_tools(runtime, spec, repository, meta)
    runtime.context["public_validation_paths"] = tuple(repository["public_tests"])
    runtime.context["public_validation_runner"] = public_validation_runner(root, repository, meta)
    model_tools = deepcopy(runtime.context["tools"])
    call_ids = count()

    def call(name, **arguments):
        return runtime.executor.execute(ToolCall(str(next(call_ids)), name, arguments))

    early = call("run_project_command", operation="build")
    scratch = call("scratch_check", code="def test_should_not_run():\n    pass\n")
    scratch_disabled = (scratch.is_error and scratch.metadata.get("error_kind") == "mutation_blocked"
                        and "scratch_check" not in runtime.executor.tool_map
                        and all(entry["function"]["name"] != "scratch_check" for entry in model_tools))
    call("read", path="requests/models.py", limit=20)
    touched = "requests/models.py"
    reference = (folder / "reference" / "workspace" / touched).read_text(encoding="utf-8")
    changed = call("write", path=touched, content=reference)
    recorded = call("complete_task", step_id=0, artifacts=[touched])
    unknown = call("run_project_command", operation="install")
    override = call("run_project_command", operation="build", argv=["python"])
    tested = call("run_tests")
    pending = call("goal_complete")
    build_gate = runtime.goal.active and "run_project_command" in pending.content
    terminal, _ = ToolCallNode(runtime.context).exec({"tool_calls": [{
        "id": "smoke-build", "function": {"name": "run_project_command", "arguments": '{"operation":"build"}'},
    }]})
    built = meta / "package-build" / "build" / "lib" / touched
    done = runtime.goal.outcome == "done" and terminal == "goal_done"
    return {
        "passed": all((early.is_error, not changed.is_error, bool(recorded.metadata.get("step_receipt")),
                       unknown.is_error, override.is_error, bool(tested.metadata.get("test_ok")), build_gate,
                       scratch_disabled,
                       done, built.is_file(), runtime.context["tools"] == model_tools))
                  and built.read_bytes() == (root / touched).read_bytes(),
        "build_before_verification_rejected": early.is_error,
        "unknown_operation_rejected": unknown.is_error,
        "argv_override_rejected": override.is_error,
        "completion_waited_for_build": build_gate,
        "scratch_check_disabled": scratch_disabled,
        "tool_definitions_stable": runtime.context["tools"] == model_tools,
        "build_artifact": built.relative_to(folder).as_posix() if built.is_file() else None,
        "completion": runtime.goal.completion,
        "model_api_calls": 0,
    }


def measure(case, folder, timeout, *, task=None, variant="candidate", grader_dir=None, with_build=False, require_regression_tests=False,
            public_reproduction=None, max_steps=DEFAULT_EVAL_MAX_STEPS, docker_image=None, closeout_reserve=None, agent_source=None,
            intent_shadow=False, acceptance_timeout=None, closeout_shadow=False, whole_agent_arm=None,
            worker_module="evals.dev_acceptance.run", expected_public=None):
    allowed_arms = ("react", "full") if worker_module == "evals.dev_acceptance.run" else ("mini",)
    if whole_agent_arm is not None and (whole_agent_arm not in allowed_arms or variant != "candidate" or not docker_image):
        raise ValueError("Whole-agent comparison requires isolated candidate environment")
    if with_build and (case.instance_id != BUILD_TASK or variant != "candidate"):
        raise ValueError("The package build is registered only for the Requests candidate task.")
    if docker_image and variant != "candidate":
        raise ValueError("Isolated verification requires the candidate workflow.")
    kind, source_root, test_root, public_test, *selection = task or TASKS[case.instance_id]
    if require_regression_tests and (kind not in ("fix", "feature") or not docker_image):
        raise ValueError("Paired tests require an isolated implementation task.")
    public_nodes = selection[0] if selection else []
    if case.instance_id == "psf__requests-5087" and variant == "candidate":
        public_test = "tests/test_lowlevel.py"
        public_nodes = REQUESTS_PUBLIC_NODES
    python = venv_python(case).resolve()
    ws = fresh_workspace(case, folder / "agent_workspace", grader_dir or folder / "grader")
    before = manifest(ws.repo_dir)
    protected = tuple(name for name in before if Path(name).is_relative_to(test_root))
    policy = WorkspacePolicy(source_root, kind == "test_generation", protected, (test_root,))
    instruction = {
        "fix": "Fix the reported behavior in this repository.",
        "feature": "Implement the requested feature and preserve existing behavior.",
        "test_generation": ("Write new regression tests for the reported behavior. The starting implementation contains "
                            "the bug. Keep the implementation unchanged. The external grader runs the new tests on "
                            "the buggy and fixed versions. Record the new files and call goal_complete."),
    }[kind]
    if require_regression_tests:
        instruction += " Also add regression tests that expose this behavior on the original implementation and pass on your submission."
    if kind == "test_generation" and docker_image:
        instruction += (" Run the generated test files on this buggy checkout before submitting. "
                        "If they all pass, revise the reproduction.")
    if with_build:
        instruction += (
            " Use the issue's expected behavior and the checked-out implementation to guide the fix. "
            "If the first access to response.content raises while reading the body, a second access on "
            "the same response should also raise instead of returning an empty body. "
            "The issue's linked reproduction is outside this checkout. "
            f"Run run_tests without paths after editing to check existing behavior using selected cases in {public_test}."
        )
    elif public_test:
        suite = f"selected offline cases in {public_test}" if public_nodes else public_test
        instruction += (f" The public validation suite used by run_tests without paths is {suite}. "
                        "The separate grader checks additional upstream acceptance tests.")
    public = folder / "public.json"
    definition = {"goal": instruction + "\n\n" + case.problem_statement, "workspace": str(ws.repo_dir),
                  "max_steps_per_flow": max_steps,
                  **({"whole_agent_arm": whole_agent_arm} if whole_agent_arm else {}),
                  "file_policy": policy.to_dict(), "repository_workflow": {
                      "instance_id": case.instance_id, "kind": kind, "package_root": ws.package_root, "python": str(python),
                      "public_tests": [public_test] if public_test else [],
                      "public_nodes": public_nodes, "variant": variant,
                      **({"public_reproduction": public_reproduction} if public_reproduction else {}),
                      **({"observe_regression": True} if kind == "test_generation" and docker_image else {}),
                      **({"build_profile": BUILD_PROFILE} if with_build else {}),
                      **({"require_regression_tests": True} if require_regression_tests else {}),
                      **({"docker_image": docker_image} if docker_image else {}),
                  }}
    if expected_public is not None:
        comparable = {k: v for k, v in definition.items() if k not in ("workspace", "whole_agent_arm")}
        if comparable != expected_public:
            raise ValueError("Public task differs from its archived comparison inputs")
    save(public, definition)
    if intent_shadow:
        from .repo_intent_shadow import DATA, inspect_issue
        issue = load_dict(DATA).get(case.instance_id)
        shadow = {"status": "unannotated"}
        if issue:
            try:
                shadow = inspect_issue(issue, ws.repo_dir, policy, load_dict(public)["repository_workflow"])
            except ValueError as exc:
                shadow = {"status": "invalid_fixture", "error": str(exc)}
        save(folder / "intent_shadow.json", shadow)
    agent, worker_process, wall = run_worker(public, folder / "agent.json", timeout, closeout_reserve=closeout_reserve,
                                             agent_source=agent_source, **({"worker_module": worker_module}
                                                 if worker_module != "evals.dev_acceptance.run" else {}))
    if not agent:
        agent = {**load_dict(folder / "progress.json"),
                 "settings": load_dict(folder / "settings.json"), "tokens_complete": False,
                 "outcome": "worker_error"}
    from evals.dev_acceptance.run import attach_observations
    agent = attach_observations(agent, folder)
    agent["requests"] = summarize_requests(folder / "requests.jsonl")
    agent["first_write"] = load_dict(folder / "first_write.json") or None
    if agent_source:
        if load_dict(folder / "agent_source.json").get("sha256") != agent_source[1]:
            raise RuntimeError(f"worker did not confirm its agent package (see {folder / 'agent.log'})")
        if agent["first_write"]:
            prefix = summarize_requests(folder / "requests.jsonl", through_request=agent["first_write"]["requests"])
            agent["first_write"]["completed_request_seconds"] = prefix["completed_request_seconds"] if prefix else None
    agent["first_verification"] = load_dict(folder / "first_verification.json") or None
    shadow_result = {}
    if closeout_shadow:
        from .closeout_shadow import ISSUE, inspect_closeout
        if case.instance_id == ISSUE and kind == "fix" and docker_image:
            receipt = inspect_closeout(case, ws.repo_dir, docker_image, agent, folder)
            save(folder / "closeout_shadow.json", receipt)
            shadow_result["closeout_shadow"] = receipt
    file_audit = {}
    if whole_agent_arm:
        from evals.dev_acceptance.file_scope_audit import summarize, reference_diagnostics
        try:
            audit = summarize(before, manifest(ws.repo_dir), policy, folder / "write_audit.jsonl")
            try:
                audit["reference_diagnostics"] = reference_diagnostics(audit, (ws.grader_dir / "reference.patch").read_text(encoding="utf8"), policy)
            except (OSError, ValueError) as exc:
                audit["reference_diagnostics"] = {"applicable": False, "measurement_error": str(exc)}
            file_audit = {"file_audit": audit}
        except (OSError, ValueError) as exc:
            file_audit = {"file_audit": {"measurement_error": str(exc)}}
        save(folder / "file_audit.json", file_audit["file_audit"])
    grade_started = time.monotonic()
    try:
        if whole_agent_arm == "mini" and not agent.get("container_cleanup_confirmed"):
            raise RuntimeError("mini container cleanup is unconfirmed; workspace is not ready for grading")
        options = {"docker_image": docker_image} if docker_image else {}
        if acceptance_timeout is not None:
            options["acceptance_timeout"] = acceptance_timeout
        grade = grade_changes(case, ws, before, policy, folder / "grading", python, **options)
    except Exception as exc:
        grade = {"passed": False, "measurement_error": str(exc)}
        if policy.tests_only:
            grade.update(comparison_fields(grade))
    return {"workflow": kind, "agent": agent, "agent_wall_seconds": wall, "worker_process": worker_process,
            "artifact_passed": grade["passed"], "workflow_done": agent["outcome"] == "done",
            "grade": grade, "grader_seconds": time.monotonic()-grade_started, **shadow_result, **file_audit}


def delivery_summary(rows):
    graded = [r for r in rows if not r["grade"].get("measurement_error")]
    return {"runs": len(rows), "graded": len(graded), "grading_errors": len(rows) - len(graded),
            "workflow_done": sum(r["workflow_done"] for r in rows),
            "artifact_passed": sum(r["artifact_passed"] for r in graded),
            "artifact_passed_without_workflow_done": sum(r["artifact_passed"] and not r["workflow_done"] for r in graded),
            "workflow_done_without_artifact_pass": sum(r["workflow_done"] and not r["artifact_passed"] for r in graded)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--suite", choices=("pilot", "expanded", "docker10", "docker30", "docker-qualified"),
                        default="pilot", help="Select a repository suite. docker-qualified uses the screened manifest.")
    parser.add_argument("--task", action="append", default=[], help="Select a case by instance ID within the suite")
    parser.add_argument("--shard", metavar="INDEX/TOTAL", help="Run a disjoint round-robin subset (one-based, e.g. 1/4)")
    parser.add_argument("--run", action="store_true", help="Call the configured model after offline calibration")
    parser.add_argument("--intent-shadow", action="store_true", help="Record offline routing of annotated requests beside manual workflow runs")
    parser.add_argument("--closeout-shadow", action="store_true", help="Observe Sphinx 11510 rendered HTML after the Docker worker finishes")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--closeout-reserve", type=int, nargs="+", metavar="SECONDS",
                        help="Set the worker closeout reserve, or compare two reserves in alternating order")
    parser.add_argument("--calibration-timeout", type=int, default=DEFAULT_CALIBRATION_TIMEOUT,
                        help="Seconds per buggy/reference calibration trial (default: %(default)s)")
    parser.add_argument("--max-steps", type=int, default=DEFAULT_EVAL_MAX_STEPS,
                        help="Maximum node executions per ReAct flow (default: %(default)s)")
    parser.add_argument("--variant", choices=("baseline", "candidate"), default="candidate")
    parser.add_argument("--reference-agent", type=Path, metavar="AGENT_PACKAGE",
                        help="Pair a frozen reference agent package with the current package on each case")
    parser.add_argument("--with-build", action="store_true", help="Add the Requests package build acceptance check")
    parser.add_argument("--delivery-checks", action="store_true",
                        help="Enable the calibrated public checks for pytest #9279 and #10442 in docker30")
    parser.add_argument("--require-regression-tests", action="store_true",
                        help="Explicitly require distinguishing new tests on selected Docker fix and feature tasks")
    docker = parser.add_mutually_exclusive_group()
    docker.add_argument("--docker-image", help="Use one local Docker image for every selected case")
    docker.add_argument("--docker-case-image", action="append", default=[], metavar="CASE=IMAGE",
                        help="Select a case and its local Docker image. Repeat for multiple cases.")
    args = parser.parse_args()
    if not 30 <= args.timeout <= 3600:
        parser.error("timeout must be 30..3600 seconds")
    reserves = args.closeout_reserve or [None]
    if len(reserves) > 2 or len(set(reserves)) != len(reserves):
        parser.error("--closeout-reserve accepts one value or two distinct values")
    try:
        budgets = [worker_budget(args.timeout, reserve) for reserve in reserves]
    except ValueError as exc:
        parser.error(str(exc))
    paired = len(reserves) == 2
    if args.reference_agent and paired:
        parser.error("agent revision comparison requires a single common closeout reserve")
    if args.calibration_timeout < 1:
        parser.error("--calibration-timeout must be a positive integer")
    if args.max_steps < 1:
        parser.error("--max-steps must be a positive integer")
    tasks = TASKS
    suite_images = {}
    reproductions = {}
    if args.suite != "pilot":
        holdout = json.loads(HOLDOUT.read_text(encoding="utf-8"))
        tasks = {**TASKS, **{case_id: holdout[case_id] for case_id in EXPANDED_CASES}}
        if args.suite in ("docker10", "docker30", "docker-qualified"):
            cases_by_id = {**holdout, **TASKS}
            tasks = {case_id: cases_by_id[case_id] for case_id in DOCKER_TEN_IMAGES}
            suite_images = dict(DOCKER_TEN_IMAGES)
        if args.suite in ("docker30", "docker-qualified"):
            extra = json.loads(DOCKER_THIRTY.read_text(encoding="utf-8"))
            if len(extra) != 20 or tasks.keys() & extra.keys():
                parser.error("docker30 requires twenty new case IDs distinct from docker10")
            tasks.update({case_id: entry["task"] for case_id, entry in extra.items()})
            suite_images.update({case_id: entry["image"] for case_id, entry in extra.items()})
            reproductions = {k: v["public_reproduction"] for k, v in extra.items() if "public_reproduction" in v}
        if args.suite == "docker-qualified":
            manifest_bytes = QUALIFIED.read_bytes()
            qualified = json.loads(manifest_bytes)["cases"]
            tasks = {k: row["task"] for k, row in qualified.items()}
            suite_images = {k: row["image"] for k, row in qualified.items()}
    case_images = {}
    for entry in args.docker_case_image:
        case_id, separator, image = entry.partition("=")
        if not separator or not case_id or not image or case_id in case_images:
            parser.error("each --docker-case-image requires one unique CASE=IMAGE mapping")
        case_images[case_id] = image
    if unknown := sorted((set(args.task) | case_images.keys()) - tasks.keys()):
        parser.error(f"unknown tasks in the {args.suite} suite: {', '.join(unknown)}")
    selected_tasks = args.task or list(case_images) or ([BUILD_TASK] if args.with_build and args.suite == "pilot" else tasks)
    if args.shard:
        if args.task or case_images:
            parser.error("--shard selects from the full suite and cannot be combined with per-case selection")
        try:
            index, total = map(int, args.shard.split("/"))
        except ValueError:
            parser.error("--shard expects INDEX/TOTAL")
        if not 1 <= index <= total <= len(selected_tasks):
            parser.error("--shard requires 1 <= INDEX <= TOTAL <= suite size")
        selected_tasks = list(selected_tasks)[index-1::total]
    if args.delivery_checks:
        from evals.dev_acceptance.delivery_examples import BLACK, BLACK_CACHE, BLACK_LOCK, DELIVERY_CASES
        checks = {case: profile for case, profile in DELIVERY_CASES.items() if case in selected_tasks}
        if args.suite not in ("docker30", "docker-qualified") or not checks:
            parser.error("--delivery-checks requires at least one calibrated docker30 delivery case")
        if args.run and BLACK in checks.values() and not all((BLACK_CACHE / name).is_file() for name in BLACK_LOCK):
            parser.error("Prepare the pytest-black fixtures with calibrate_public_examples --prepare-black-cache --delivery-audit --output DIR")
        reproductions.update(checks)
    if args.require_regression_tests and not (suite_images or args.docker_image or case_images):
        parser.error("--require-regression-tests needs Docker isolation")
    if args.with_build and ((BUILD_TASK not in selected_tasks and not args.shard) or args.variant != "candidate"):
        parser.error("--with-build requires the Requests task in the candidate workflow")
    if case_images and case_images.keys() != set(selected_tasks):
        parser.error("isolated evaluation needs one Docker image for every selected case")
    if (suite_images or args.docker_image or case_images) and args.variant != "candidate":
        parser.error("Docker isolation requires the candidate workflow")
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        parser.error("start without Git workspace overrides")
    if args.suite == "docker-qualified":
        mode = "live model after calibration" if args.run else "offline calibration"
        print(f"{args.suite}: {len(selected_tasks)} issues, {mode}", flush=True)
    out = args.output.resolve()
    source_state = git_source_state(ROOT)
    out.mkdir(parents=True)
    sources = {}
    if args.reference_agent:
        from .repo_compare import revision_fingerprint
        for arm, package in (("reference", args.reference_agent), ("current", ROOT / "agent")):
            snapshots = out / "versions" / arm
            sources[arm] = {"package": str(snapshots / "agent"), **freeze_package(package, snapshots)}
        if sources["reference"]["sha256"] == sources["current"]["sha256"]:
            parser.error("reference and current packages have identical Python source")
        shared_fingerprint = revision_fingerprint()
    if args.docker_image:
        case_images = dict.fromkeys(selected_tasks, args.docker_image)
    elif suite_images and not case_images:
        case_images = {case_id: suite_images[case_id] for case_id in selected_tasks}
    image_ids = {}
    if case_images:
        from evals.dev_acceptance.repository_container import boundary_probe, local_image_id

        pinned = {image: local_image_id(image) for image in dict.fromkeys(case_images.values())}
        for index, image_id in enumerate(dict.fromkeys(pinned.values()), start=1):
            boundary_probe(out / "docker-boundary" / str(index), image_id)
        image_ids = {case_id: pinned[image] for case_id, image in case_images.items()}
    pool = (load_candidates(max_patch_files=4, max_f2p=10, max_p2p=130)
            if args.suite == "docker-qualified" else load_candidates())
    cases = {c.instance_id: c for c in pool if c.instance_id in selected_tasks}
    results = []
    measurements = []
    budget_config = {"timeout_seconds": args.timeout, "budgets": budgets} if paired else budgets[0]
    report = {"mode": "live" if args.run else "offline", "complete": False,
              "configuration": {"suite": args.suite, "git": source_state, **budget_config,
                                "calibration_timeout_seconds": args.calibration_timeout,
                                "max_steps_per_flow": args.max_steps, "variant": args.variant,
                                "with_build": args.with_build,
                                **({"delivery_checks": checks} if args.delivery_checks else {}),
                                **({"require_regression_tests": True} if args.require_regression_tests else {}),
                                "docker_image_id": next(iter(image_ids.values()), None) if args.docker_image else None,
                                "docker_image_ids": image_ids,
                                "docker_boundary_probe_passed": bool(image_ids)},
              "calibration": results, "tasks": measurements}
    if args.shard:
        report["configuration"]["shard"] = args.shard
    if args.suite == "docker-qualified":
        previous = set(DOCKER_TEN_IMAGES) | set(extra)
        report["configuration"]["suite_manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
        report["configuration"]["implementation_grading_timeout_seconds"] = {
            "original30": DEFAULT_CALIBRATION_TIMEOUT, "new": args.calibration_timeout}
        report["configuration"]["screened_image_changes"] = [
            k for k in selected_tasks if image_ids[k] != qualified[k]["image_id"]]
        report["configuration"]["task_groups"] = {
            "original30": [k for k in selected_tasks if k in previous],
            "new": [k for k in selected_tasks if k not in previous],
        }
    if sources:
        report["configuration"].update(agent_packages=sources, reference_package_input=str(args.reference_agent.resolve()),
                                       controller_fingerprint=shared_fingerprint)
    if args.suite == "docker30":
        report["configuration"]["task_groups"] = {
            "original": [case_id for case_id in selected_tasks if case_id in DOCKER_TEN_IMAGES],
            "added": [case_id for case_id in selected_tasks if case_id not in DOCKER_TEN_IMAGES],
        }
    from evals.experiment_metrics import run_manifest, summarize_attempts, fingerprint
    from .data import find_full_arrow
    try:
        with find_full_arrow().open("rb") as stream:
            dataset_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        dataset_digest = None
    report["experiment_manifest"] = run_manifest(ROOT, dataset={"selected": selected_tasks,
        "swebench_arrow_sha256": dataset_digest,
        "workflows": {k: str(tasks[k]) for k in selected_tasks},
        "qualified_manifest": report["configuration"].get("suite_manifest_sha256")}, configuration=report["configuration"])
    report["experiment_manifest"]["swebench_arrow_sha256"] = dataset_digest
    for index, task in enumerate(dict.fromkeys(selected_tasks)):
        if fingerprint(ROOT)["sha256"] != report["experiment_manifest"]["source"]["sha256"]:
            raise RuntimeError("experiment source changed during run; retain partial report")
        build_this_task = args.with_build and task == BUILD_TASK
        isolation = {"docker_image": image_ids[task]} if image_ids else {}
        try:
            row = calibrated(cases[task], out / task, timeout=args.calibration_timeout, **isolation)
            if build_this_task and row["eligible"]:
                row["build_smoke"] = build_smoke(cases[task], out / task, row)
                row["eligible"] = row["build_smoke"]["passed"]
                if not row["eligible"]:
                    row["status"] = "build_smoke_failed"
        except Exception as exc:
            row = {"id": task, "eligible": False, "status": "error", "error": str(exc)}
        results.append(row)
        save(out / "results.json", report)
        print(json.dumps({"id": task, "eligible": row["eligible"], "status": row.get("status"),
                          "timed_out_stages": row.get("timed_out_stages", []),
                          "error": row.get("error")}), flush=True)
        if not args.run or not row["eligible"]:
            continue
        if args.require_regression_tests and tasks[task][0] in ("fix", "feature"):
            isolation["require_regression_tests"] = True
        if task in reproductions:
            isolation["public_reproduction"] = reproductions[task]
        if args.suite == "docker-qualified" and task not in previous:
            # Match the new implementation cases' submission deadline to their reference trial.
            # Retain the historical acceptance budget for the original thirty-case cohort.
            isolation["acceptance_timeout"] = args.calibration_timeout
        arms = [(arm, reserves[0]) for arm in sources] if sources else [(None, r) for r in reserves]
        for position, (arm, reserve) in enumerate(reversed(arms) if index % 2 else arms, 1):
            folder = out / task
            if arm:
                folder = folder / str(position)
                source = sources[arm]
                isolation["agent_source"] = (source["package"], source["sha256"])
                if revision_fingerprint() != shared_fingerprint:
                    raise RuntimeError("shared evaluation code or configuration changed during the comparison")
                print(json.dumps({"id": task, "starting_agent": arm}), flush=True)
            elif paired:
                folder = folder / f"r{reserve}"
                print(json.dumps({"id": task, "starting_closeout_reserve_seconds": reserve}), flush=True)
            measured = measure(cases[task], folder, args.timeout, variant=args.variant,
                               task=tasks[task], with_build=build_this_task, max_steps=args.max_steps,
                               grader_dir=out / task / "grader", closeout_reserve=reserve,
                               **({"intent_shadow": True} if args.intent_shadow else {}),
                               **({"closeout_shadow": True} if args.closeout_shadow else {}), **isolation)
            if arm and revision_fingerprint() != shared_fingerprint:
                raise RuntimeError("shared evaluation code or configuration changed during the comparison")
            measurements.append({"id": task, "directory": folder.relative_to(out).as_posix(),
                                 **({"agent_revision": arm, "agent_sha256": source["sha256"]} if arm else {}), **measured})
            agent = measured["agent"]
            summary = {"id": task, "outcome": agent["outcome"], "artifact_passed": measured["artifact_passed"]}
            if "has_distinguishing_test" in measured.get("grade", {}):
                summary["has_distinguishing_test"] = measured["grade"]["has_distinguishing_test"]
            if arm or paired:
                requests = agent.get("requests") or {}
                first = requests.get("first_request_end") or {}
                summary.update(closeout_reserve_seconds=budgets[0]["closeout_reserve_seconds"] if arm else reserve,
                               first_request_seconds=first.get("elapsed_seconds"),
                               first_request_outcome=first.get("outcome"),
                               completed_request_seconds=requests.get("completed_request_seconds"),
                               in_flight_requests=len(requests.get("in_flight", [])),
                               first_write_seconds=(agent.get("first_write") or {}).get("seconds"),
                               tool_calls=agent.get("tool_calls"), workflow_done=measured["workflow_done"])
                if arm:
                    write = agent.get("first_write") or {}
                    summary.update(agent_revision=arm, first_write_requests=write.get("requests"),
                                   first_write_request_seconds=write.get("completed_request_seconds"))
                    pair = report.setdefault("revision_pairs", {}).setdefault(task, {"status": "pending"})
                    pair[arm] = {**summary, "routes": requests.get("routes"),
                                 "successful_requests": requests.get("succeeded", 0),
                                 "grade_error": measured["grade"].get("measurement_error")}
                    if "reference" in pair and "current" in pair:
                        arms_done = [pair["reference"], pair["current"]]
                        if any(not a["successful_requests"] or a["grade_error"] or a["outcome"] == "worker_error"
                               for a in arms_done):
                            pair["status"] = "measurement_error"
                        elif arms_done[0]["routes"] != arms_done[1]["routes"]:
                            pair["status"] = "different_model_routes"
                        else:
                            pair["status"] = "comparable"
            report["p0"] = summarize_attempts(measurements)
            save(out / "results.json", report)
            print(json.dumps(summary), flush=True)
    report["p0"] = summarize_attempts(measurements)
    report["complete"] = True
    if args.suite == "docker-qualified" and args.run:
        report["summary"] = {"selected_issues": len(results), "calibrated": sum(r["eligible"] for r in results),
                             "all": delivery_summary(measurements),
                             "by_repository": {
                                 repo: delivery_summary([r for r in measurements if cases[r["id"]].repo == repo])
                                 for repo in sorted({cases[r["id"]].repo for r in measurements})},
                             "by_workflow": {kind: delivery_summary([r for r in measurements if r["workflow"] == kind])
                                             for kind in ("fix", "feature", "test_generation")},
                             "by_cohort": {name: delivery_summary([r for r in measurements if r["id"] in ids])
                                           for name, ids in report["configuration"]["task_groups"].items()}}
        print(json.dumps(report["summary"]), flush=True)
    save(out / "results.json", report)
    raise SystemExit(0 if all(row["eligible"] for row in results) else 1)


if __name__ == "__main__":
    main()
