"""Contract and evidence for registered Python script failure repair."""
from copy import deepcopy
from pathlib import Path
import re
import shlex
from types import SimpleNamespace

from tools.execution.script_sandbox import ProjectRuntimeProfile, execute_script
from tools.verification.verification_cache import fingerprint


_REQUEST = re.compile(
    r"(?:这个)?项目(?:运行不了|启动不了|启动失败|跑不起来)\s*[，,；;]\s*"
    r"(?:(?:入口(?:是|为)?\s*`?|(?:运行|启动)命令(?:是|为)?\s*`?python(?:3)?\s+)"
    r"(?P<entry>[A-Za-z0-9_][A-Za-z0-9_./-]*\.py)`?\s*[，,；;]\s*)?"
    r"(?:帮我修好|请修复|帮我修一下)[。！!]?$")


def parse_script_request(text):
    return _REQUEST.fullmatch(text.strip())


def script_entry_reply(text):
    match = re.fullmatch(r"(?:入口(?:是|为)?\s*)?`?([A-Za-z0-9_][A-Za-z0-9_./-]*\.py)`?[。！!]?$", text.strip())
    return match[1] if match else None


def requires_runtime(spec):
    return getattr(spec, "runtime_profile", None) is not None


def validate_runtime_spec(spec):
    profile = getattr(spec, "runtime_profile", None)
    if profile is None:
        if spec.acceptance == "script_runtime":
            raise ValueError("Script acceptance requires a registered runtime profile")
        return
    if (not isinstance(profile, ProjectRuntimeProfile) or spec.source != "web_structured"
            or spec.action != "fix" or spec.acceptance not in ("tests", "script_runtime")
            or spec.write_scope or spec.read_scope != (".",) or spec.plan is None
            or [t.workflow for t in spec.plan.tasks] != ["discovery", "bugfix", "verification"]
            or spec.plan.tasks[1].target_file):
        raise ValueError("Script runtime requires a bounded discovery/repair/verification contract")
    profile.validate_workspace(spec.workspace_root)


def make_script_goal(text, root, profile):
    from agent.planning.task_plan import plan_with_verification
    from agent.planning.decisions import Goal, GoalSpec
    from agent.safety.policy import RISK_R2, requires_confirmation
    from agent.planning.workspace import has_test_infra
    from intent.taxonomy import IntentTask
    acceptance = "tests" if has_test_infra(root) else "script_runtime"
    tasks = (IntentTask("explain", "read", workflow="discovery"),
             IntentTask("fix", "modify", depends_on=(0,), workflow="bugfix"))
    spec = GoalSpec(text, "fix", root.resolve(), operation="modify", scope=(), acceptance=acceptance,
                    source="web_structured", risk_tier=RISK_R2, plan=plan_with_verification(text, tasks, acceptance),
                    read_scope=(".",), write_scope=(), runtime_profile=profile, commit_policy="manual")
    return Goal(spec, reason="registered_script_repair", requires_confirmation=requires_confirmation(RISK_R2))


def validate_runtime_baseline(baseline):
    if baseline is None:
        return
    if (not isinstance(baseline, dict) or baseline.get("status") != "script_failed"
            or type(baseline.get("exit_code")) is not int or not 1 <= baseline["exit_code"] <= 123
            or any(not isinstance(baseline.get(k), str) or not re.fullmatch(r"[0-9a-f]{64}", baseline[k])
                   for k in ("profile", "workspace"))
            or not isinstance(baseline.get("image_id"), str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", baseline["image_id"])
            or any(not isinstance(baseline.get(k), str) or len(baseline[k]) > 65536 for k in ("stdout", "stderr"))):
        raise ValueError("invalid script failure baseline")


def _matches(profile, row):
    return bool(row and row.get("profile") == profile.identity and row.get("image_id") == profile.image_id)


def _current(goal, ledger, *, spec=None):
    spec = spec or goal.spec
    record = getattr(ledger, "script_runtime", None) or {}
    if (not requires_runtime(spec) or not _matches(spec.runtime_profile, record.get("result"))
            or record.get("generation") != goal.generation or record.get("revision") != ledger.revision):
        return None
    return record


def baseline_rejection(goal, ledger, *, check_workspace=True):
    if not requires_runtime(goal.spec):
        return None
    baseline = goal.progress.runtime_baseline
    profile = goal.spec.runtime_profile
    record = _current(goal, ledger)
    if not _matches(profile, baseline) or not record or record["stage"] != "baseline":
        return "Run run_project() in discovery to reproduce the registered script failure before editing."
    if record["result"]["status"] != "script_failed" or baseline != record["result"]:
        return "The registered script did not reproduce a usable failure; inspect the environment or report the blocker."
    if check_workspace and fingerprint(goal.spec.workspace_root, bounded=True, exclude=record["exclude"]) != baseline["workspace"]:
        return "Workspace changed after the baseline run. Do not edit against a stale diagnosis."
    return None


def runtime_rejection(goal, ledger, *, check_workspace=True):
    if not requires_runtime(goal.spec):
        return None
    profile = goal.spec.runtime_profile
    baseline = goal.progress.runtime_baseline
    if not _matches(profile, baseline):
        return "No valid pre-edit failure baseline exists for this script profile."
    record = _current(goal, ledger)
    if not record or record["stage"] != "verification" or record["result"].get("status") != "passed":
        return "Run run_project() after submitting the repair; the same registered script must exit successfully."
    result = record["result"]
    if result.get("exit_code") != 0 or result.get("workspace") == baseline.get("workspace"):
        return "Runtime comparison lacks a successful execution of changed workspace inputs."
    if check_workspace and fingerprint(goal.spec.workspace_root, bounded=True, exclude=record["exclude"]) != result["workspace"]:
        ledger._mark_dirty()
        return "Workspace changed after script verification. Run run_project() again."
    return None


def runtime_report(goal, ledger, spec):
    if not requires_runtime(spec):
        return None
    baseline = getattr(goal.progress, "runtime_baseline", None)
    record = _current(goal, ledger, spec=spec)
    result = record.get("result") if record else None
    verdict = ("failure_resolved" if baseline and record and record["stage"] == "verification"
               and result.get("status") == "passed" and result.get("exit_code") == 0
               and result.get("workspace") != baseline.get("workspace")
               and fingerprint(spec.workspace_root, bounded=True, exclude=record["exclude"]) == result.get("workspace")
               else "not_verified")
    return {"profile": spec.runtime_profile.to_dict(), "baseline": deepcopy(baseline),
            "latest": deepcopy(result), "verdict": verdict}


def make_run_project_tool(goal, ledger, context, exclusions):
    from tools.builtins.tool_def import Tool, ToolOutput, PARALLEL_EXCLUSIVE

    def run_project():
        from core.request_budget import request_budget
        if not goal.active or not requires_runtime(goal.spec) or goal.recovery_uncertain:
            return "No registered script runtime is available for this task."
        progress = goal.progress
        stage = "baseline" if progress.current and progress.current.workflow == "discovery" else "verification"
        if stage == "verification" and (progress.current is not None and progress.current.workflow != "verification"):
            return "Register the repair before running final script verification."
        if stage == "verification" and not _matches(goal.spec.runtime_profile, progress.runtime_baseline):
            return "Missing original failure baseline."
        budget = request_budget.get()
        deadline = context().get("active_closeout_deadline")
        if budget is not None:
            deadline = min(deadline, budget.deadline) if deadline is not None else budget.deadline
        exclude = tuple(exclusions())
        profile = goal.spec.runtime_profile
        row = execute_script(goal.spec.workspace_root, profile, exclude, deadline=deadline)
        if not _matches(profile, row):
            raise ValueError("Runner result does not match the registered profile")
        if stage == "baseline" and row["status"] == "script_failed":
            validate_runtime_baseline(row)
            if progress.runtime_baseline is not None and progress.runtime_baseline["workspace"] != row["workspace"]:
                return ToolOutput("Workspace changed since original failure capture; restart diagnosis in a new task.",
                                  {"script_runtime": row})
            progress.runtime_baseline = deepcopy(row)
        ledger.script_runtime = {"generation": goal.generation, "revision": ledger.revision,
                                 "stage": stage, "result": deepcopy(row), "exclude": exclude}
        message = (f"Registered script {profile.entrypoint}: {row['status']} (exit={row['exit_code']})\n"
                   + row["stdout"][-4000:] + "\n" + row["stderr"][-4000:])
        if row["status"] == "environment_blocked":
            message += "\nThe environment or required input is unavailable. Do not fake a source repair or run on the host."
        if stage == "baseline" and row["status"] == "passed":
            message += "\nOriginal failure was not reproduced. Do not edit blindly; report the result."
        return ToolOutput(message, {"script_runtime": row, "script_runtime_stage": stage,
                                    "side_effect_unknown": row["status"] in ("inputs_changed", "cleanup_unconfirmed")})

    return Tool("run_project", "Run the fixed, registered Python script in a local Docker sandbox. "
                "Use during discovery to reproduce the failure, then after registering the repair for final verification. "
                "No command or arguments can be supplied by the model.",
                {"type": "object", "properties": {}, "additionalProperties": False}, run_project,
                parallelism=PARALLEL_EXCLUSIVE, timeout=70)


def script_test_runner(goal, exclusions, deadline, events, *, profile_override=None):
    """Use the same pinned source-only sandbox for the existing full pytest suite."""
    from tools.verification.pytest_capture import instrument, command_result

    def run(command, cwd, timeout):
        argv = shlex.split(command)
        if argv not in (["python", "-m", "compileall", "-q", "."], ["python", "-m", "pytest", "-q"]):
            return 125, "Unregistered verification command for script sandbox"
        marker = None
        if argv[2] == "pytest":
            argv, marker = instrument(argv)
        # Keep the registered environment and entrypoint; allow only a host-generated verification invocation.
        profile = profile_override or goal.spec.runtime_profile
        from core.request_budget import request_budget
        import time
        command_deadline = time.monotonic() + timeout
        if deadline is not None:
            command_deadline = min(command_deadline, deadline)
        budget = request_budget.get()
        if budget is not None:
            command_deadline = min(command_deadline, budget.deadline)
        row = execute_script(goal.spec.workspace_root, profile, tuple(exclusions()), deadline=command_deadline, python_args=argv[1:])
        events.append({"command": command, "status": row["status"], "exit_code": row["exit_code"],
                       "image_id": row["image_id"], "workspace": row["workspace"]})
        if row["status"] not in ("passed", "script_failed"):
            return 125, row["stderr"] or row["status"]
        return command_result(SimpleNamespace(returncode=row["exit_code"], stdout=row["stdout"], stderr=row["stderr"]), marker)
    return run
