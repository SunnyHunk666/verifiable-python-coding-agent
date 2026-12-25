"""Prompt repository tasks to advance after post-edit exploration stalls."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time

from agent.verification.completion_gate import (
    completion_rejection, has_current_full_verification, has_current_project_build,
    paired_test_rejection, public_reproduction_profile, reproduction_rejection,
    requires_paired_tests, requires_project_build, verification_rejection,
)
from agent.runtime.exploration_guard import EXPLORATION_TOOLS
from agent.safety.access_scope import is_test_path
from agent.safety.task_scope import scope_for

CLOSEOUT_NUDGE_NOTE = "closeout_nudge"
ROUNDS_BEFORE_REMINDER = 3


def _implementation_artifacts(goal) -> tuple[list[str], str | None]:
    """Find the real implementation change in a single scoped implementation + verification plan."""
    progress = goal.progress
    if (not goal.active or goal.recovery_uncertain or progress is None or progress.index not in (0, 1)
            or goal.spec.acceptance != "tests"):
        return [], None
    tasks = progress.plan.tasks
    constraints = {"project_build", "paired_tests"}
    if profile := public_reproduction_profile(goal.spec):
        constraints.add("public_repro:" + profile)
    if (len(tasks) != 2 or tasks[0].workflow not in ("bugfix", "feature")
            or not tasks[0].mutating or tasks[0].depends_on or tasks[0].constraints
            or tasks[1].workflow != "verification" or tasks[1].mutating
            or set(tasks[1].constraints) - constraints):
        return [], None
    policy = goal.spec.file_policy
    if not goal.spec.scope and policy is None:
        return [], None

    try:
        scope = scope_for(goal.spec, tasks[0])
        implementation_roots = ((scope.resolve(policy.implementation),) if policy is not None
                                else tuple(scope.resolve(name) for name in goal.spec.scope))
        if scope.root in implementation_roots:
            return [], "The implementation scope covers the entire workspace."
        digests = {}
        for name, baseline in progress.artifact_baselines.items():
            path = scope.resolve(name)
            relative = path.relative_to(scope.root)
            if str(relative) != name or not scope.permits(path, write=True):
                return [], "An artifact is outside the recorded write scope."
            if relative.parts[:1] == ("_scratch",):
                continue
            if not path.is_file():
                if baseline is not None or path.exists():
                    return [], "A tracked artifact is unavailable."
                continue
            digests[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        if progress.index == 0:
            changed = progress.changed_artifacts(digests)
        else:
            receipt = progress.receipts.get("0", {})
            changed = receipt.get("changed_artifacts", [])
            if any(name not in digests or digests[name] != digest
                   for name, digest in receipt.get("artifacts", {}).items()):
                return [], "Submitted artifacts changed after registration."
        implementation_files = [scope.root / name for name in changed if not is_test_path(scope.root / name, scope.root)]
        if not any(path.is_relative_to(root) for path in implementation_files for root in implementation_roots):
            return [], "No changed implementation artifact was found in scope."
    except (OSError, ValueError, RuntimeError):
        return [], "Could not check the implementation artifacts."
    return [Path(name).as_posix() for name in changed], None


def with_submission_hint(result, goal, ledger):
    """Expose the pending implementation call alongside the evidence for this revision."""
    from tools.builtins.tool_def import ToolOutput

    progress = goal.progress
    if (result.metadata.get("verify_scope") != "full" or not result.metadata.get("test_ok")
            or progress is None or progress.current is None or not progress.current.mutating or goal.spec.acceptance != "tests"
            or verification_rejection(goal, ledger, check_workspace=False, check_build=False)):
        return result
    artifacts, _ = _implementation_artifacts(goal)
    if not artifacts:
        return result
    if requires_paired_tests(goal.spec) and set(artifacts) != set(ledger.paired_tests.get("artifacts", {})):
        return result
    arguments = {"step_id": progress.index, "artifacts": artifacts, "require_passing_tests": True}
    action = {"name": "complete_task", "arguments": arguments}
    hint = f"Verification passed. To submit the current implementation step, call complete_task with {json.dumps(arguments)}."
    first, newline, rest = result.partition("\n")
    return ToolOutput(first + "\n" + hint + newline + rest, {**result.metadata, "next_tool_call": action})


# A provider failure is not a permission to edit code or skip a plan step.
# A short, deterministic tail may finish a structured test contract using
# existing receipts and the same public verification and completion gates.
STRUCTURED_CLOSEOUT_SECONDS = 30


def _structured_tail_artifacts(goal):
    """Return the exact last-step artifacts, never inventing a discovery target."""
    progress = goal.progress
    task = progress.current
    scope = scope_for(goal.spec, task, progress)
    if not scope.exact_write_files or not scope.write:
        return [], "Last mutation has no concrete write scope."
    digests = {}
    try:
        for name in progress.artifact_baselines:
            path = scope.resolve(name)
            if not scope.permits(path, write=True):
                continue
            if str(path.relative_to(scope.root)) != name or not path.is_file():
                return [], "A recorded last-step artifact is unavailable."
            digests[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        changed = progress.changed_artifacts(digests)
        if {Path(n).as_posix() for n in changed} != {Path(n).as_posix() for n in scope.write}:
            return [], "Not every concrete last-step target has a recorded change."
        if task.workflow == "test_generation":
            from agent.verification.test_delivery import submitted_nodes
            _, rejection = submitted_nodes(progress, scope.root, changed)
            if rejection:
                return [], rejection.message
    except (OSError, ValueError, RuntimeError):
        return [], "Could not establish last-step artifacts."
    return [Path(n).as_posix() for n in changed], None


def _registered_tail_rejection(goal):
    """Check latest receipts and immutable registered content before recovery."""
    progress = goal.progress
    root = Path(goal.spec.workspace_root).resolve()
    artifacts = {}
    try:
        for index in progress.completed:
            task = progress.plan.tasks[index]
            receipt = progress.receipts.get(str(index))
            if not receipt or receipt.get("workflow") != task.workflow:
                return "A completed step lacks a matching receipt."
            if task.mutating:
                from agent.planning.task_plan import requires_changed_artifact
                if requires_changed_artifact(task) and not receipt.get("changed_artifacts"):
                    return "A registered mutation has no changed artifact."
                artifacts.update(receipt.get("artifacts", {}))
        for name, digest in artifacts.items():
            path = (root / name).resolve()
            if path != root / name or not path.is_relative_to(root) or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                return "A registered artifact changed after submission."
    except (OSError, ValueError, RuntimeError):
        return "Could not recheck the registered artifacts."
    return None


def _runtime_closeout_call(ctx, call_id, name, arguments):
    from tools.executor import ToolCall
    result = ctx["tool_executor"].execute(ToolCall(f"runtime-{name}:{call_id}", name, arguments))
    collector = ctx.get("metrics_collector")
    if collector is not None and hasattr(collector, "record_runtime_event_step"):
        metadata = result.metadata or {}
        collector.record_runtime_event_step({"kind": "model_failure_closeout_tool", "tool": name,
            "tool_call_id": call_id, "is_error": result.is_error, "duration_ms": result.duration_ms,
            "test_ok": metadata.get("test_ok"), "verification_reused": metadata.get("verification_reused"),
            "step_receipt": metadata.get("step_receipt"), "step_rejection": metadata.get("step_rejection"),
            "verify_scope": metadata.get("verify_scope"), "side_effect_unknown": metadata.get("side_effect_unknown")})
    print(f"  [Runtime] Model failure closeout: {name}: {result.content.splitlines()[0] if result.content else ''}")
    return result


def record_structured_after_model_failure(ctx, call_id):
    """Close only a final verification tail or one concrete last mutation.

    No discovery, code edits, new task selection, or acceptance relaxation.
    A pending last mutation must pass the public suite before receipt. Paired
    tests are then checked at the final stage by the ordinary run_tests tool.
    """
    goal, ledger = ctx["goal"], ctx["verify_ledger"]
    progress = goal.progress
    if (not goal.active or goal.recovery_uncertain or progress is None
            or goal.spec.acceptance != "tests"):
        return "Structured closeout requires an active, certain test contract."
    from agent.verification.completion_gate import can_auto_complete
    if rejection := _registered_tail_rejection(goal):
        return rejection
    if can_auto_complete(goal, ledger):
        return None  # The normal completion gate rechecks the workspace.
    tasks = progress.plan.tasks
    pending = progress.current
    tail = (pending is None or (pending.workflow == "verification" and progress.index == len(tasks) - 1))
    last_mutation = (pending is not None and pending.mutating and progress.index == len(tasks) - 2
                     and tasks[-1].workflow == "verification")
    if not (tail or last_mutation):
        return "Model failure left unfinished discovery or earlier delivery steps."
    artifacts = []
    if last_mutation:
        artifacts, rejection = _structured_tail_artifacts(goal)
        if rejection:
            return rejection
    elif not any(tasks[i].mutating for i in progress.completed):
        return "No registered mutation to verify."

    current = has_current_full_verification(ledger)
    rejection = verification_rejection(goal, ledger, check_build=False)
    if current and rejection:
        return rejection  # Never launder stale or mismatched green evidence.
    last = ledger.last_verification or {}
    if (not current and last.get("revision") == ledger.revision
            and last.get("verify_scope") == "full" and last.get("test_ok") is False):
        return "Public verification already failed at this revision."
    now = time.monotonic()
    outer = ctx.get("closeout_deadline")
    deadline = min(now + STRUCTURED_CLOSEOUT_SECONDS, outer if outer is not None else float("inf"))
    if ctx.get("active_closeout_deadline") is not None:
        return "Closeout is already active."
    ctx["active_closeout_deadline"] = deadline
    ran_public = False
    try:
        if not current:
            if goal.closeout.timeout_test_attempted or deadline - time.monotonic() < 3:
                return "No time for a bounded public verification attempt."
            goal.closeout.timeout_test_attempted = True
            ran_public = True
            result = _runtime_closeout_call(ctx, call_id+":public", "run_tests", {})
            if result.is_error or not result.metadata.get("test_ok") or goal.recovery_uncertain:
                return "Public verification did not pass after model failure."
            if rejection := verification_rejection(goal, ledger, check_build=False):
                return rejection
        if last_mutation:
            receipt = _runtime_closeout_call(ctx, call_id+":receipt", "complete_task", {
                "step_id": progress.index, "artifacts": artifacts, "require_passing_tests": True,
                "evidence": "Runtime registered the recorded last-step artifacts after current public verification."})
            if receipt.is_error or not receipt.metadata.get("step_receipt") or goal.recovery_uncertain:
                return "Could not register the verified last-step artifacts."
        if can_auto_complete(goal, ledger):
            return None
        # Some paired evidence is only generated after every test receipt is
        # registered. Reuse the same full-suite evidence and execute only
        # the still-missing paired checks in the normal final-stage tool.
        from agent.verification.structured_pairs import current_pair_rows, pair_rejection
        from agent.verification.test_delivery import delivery_rejection
        if ((last_mutation or not ran_public) and not any(row["verdict"] != "distinguishes_change" for row in current_pair_rows(goal, ledger))
                and pair_rejection(goal, ledger) and not delivery_rejection(goal, ledger, check_workspace=True)
                and has_current_full_verification(ledger) and deadline - time.monotonic() >= 3):
            result = _runtime_closeout_call(ctx, call_id+":pairs", "run_tests", {})
            if result.is_error or not result.metadata.get("test_ok") or goal.recovery_uncertain:
                return "Final paired verification did not pass after model failure."
        return completion_rejection(goal, ledger)
    finally:
        ctx.pop("active_closeout_deadline", None)


def record_after_model_timeout(ctx, call_id):
    from tools.executor import ToolCall

    goal = ctx["goal"]
    ledger = ctx["verify_ledger"]
    if getattr(goal.spec, "source", "") == "web_structured" and goal.spec.acceptance == "tests":
        return record_structured_after_model_failure(ctx, call_id)
    artifacts, rejection = _implementation_artifacts(goal)
    if not artifacts:
        return rejection
    deadline = ctx.get("closeout_deadline")
    can_check = (deadline is not None and deadline - time.monotonic() >= 3
                 and ctx.get("public_validation_paths") and callable(ctx.get("public_validation_runner")))
    had_full_verification = has_current_full_verification(ledger)
    public_rejection = verification_rejection(goal, ledger, check_build=False)
    if had_full_verification and public_rejection:
        # The ledger was green, but its task or workspace identity no longer matches.
        return public_rejection
    needs_build = requires_project_build(goal.spec) and not has_current_project_build(goal, ledger)
    if not can_check:
        if public_rejection:
            return public_rejection
        if needs_build:
            return "Current public verification passed; registered build remains pending."

    def call(name, arguments):
        result = ctx["tool_executor"].execute(ToolCall(f"runtime-{name}:{call_id}", name, arguments))
        print(f"  [Runtime] Model timeout closeout: {name}: {result.content.splitlines()[0] if result.content else ''}")
        return result

    if can_check:
        ctx["active_closeout_deadline"] = deadline
    try:
        if public_rejection:
            last = ledger.last_verification or {}
            if (goal.closeout.timeout_test_attempted or
                    (last.get("revision") == ledger.revision and last.get("verify_scope") == "full"
                     and last.get("test_ok") is False)):
                return "Public verification was already attempted for this patch."
            goal.closeout.timeout_test_attempted = True
            result = call("run_tests", {})
            if result.is_error or not result.metadata.get("test_ok"):
                return "Public verification did not pass after model timeout."
            rejection = verification_rejection(goal, ledger, check_build=False)
            if rejection:
                return rejection
        if goal.progress.index == 0:
            receipt = call("complete_task", {"step_id": 0, "artifacts": artifacts, "require_passing_tests": True,
                           "evidence": "Runtime recorded the patch after current public verification."})
            if receipt.is_error or not receipt.metadata.get("step_receipt"):
                return "Could not register verified artifacts."
        if requires_project_build(goal.spec) and not has_current_project_build(goal, ledger):
            if not can_check or not ctx.get("bounded_public_build") or deadline - time.monotonic() < 3:
                return "Current public verification passed; registered build remains pending."
            built = call("run_project_command", {"operation": "build"})
            if built.is_error or not built.metadata.get("build_ok"):
                return "Registered project build did not pass after model timeout."
    finally:
        ctx.pop("active_closeout_deadline", None)
    return None


@dataclass
class CloseoutGuard:
    state: tuple[int, int, bool, bool] | None = None
    exploration_rounds: int = 0
    reminded: bool = False
    timeout_test_attempted: bool = False

    def observe(self, goal, ledger, calls) -> str | None:
        progress = goal.progress
        if (ledger is None or not goal.active or goal.recovery_uncertain or progress is None
                or getattr(goal.spec, "source", "") != "repository-pilot-candidate"):
            return None
        state = (progress.index, ledger.revision, has_current_full_verification(ledger),
                 has_current_project_build(goal, ledger))
        if state != self.state:
            self.state = state
            self.exploration_rounds = 0
            self.reminded = False
        if self.reminded:
            return None
        if not calls or any(call.name not in EXPLORATION_TOOLS for call in calls):
            self.exploration_rounds = 0
            return None
        self.exploration_rounds += 1
        if self.exploration_rounds != ROUNDS_BEFORE_REMINDER:
            return None
        action = _next_action(goal, ledger)
        if action is None:
            return None
        self.reminded = True
        return "[Runtime] The workspace has task artifacts and recent rounds were exploratory. " + action


def _next_action(goal, ledger) -> str | None:
    progress = goal.progress
    task = progress.current
    if task is None or task.workflow == "verification":
        if not progress.receipts:
            return None
        return completion_rejection(goal, ledger, check_workspace=False) or "Call goal_complete({}) now."
    if not task.mutating:
        return None

    scope = scope_for(goal.spec, task, progress)
    digests = {}
    for name in progress.artifact_baselines:
        try:
            path = scope.resolve(name)
            if scope.permits(path, write=True) and path.is_file():
                content = path.read_bytes()
                if content or task.workflow != "test_generation":
                    digests[name] = hashlib.sha256(content).hexdigest()
        except (OSError, ValueError, RuntimeError):
            continue
    artifacts = [Path(name).as_posix() for name in progress.changed_artifacts(digests)]
    if not artifacts:
        return None

    arguments = f"step_id={progress.index}, artifacts={json.dumps(artifacts, ensure_ascii=True)}"
    record = f"complete_task({arguments})"
    if goal.spec.acceptance == "buggy_regression":
        return (f"Run run_tests(paths={json.dumps(json.dumps(artifacts))}) on the buggy checkout. If the test body "
                f"exposes the reported behavior, submit {record} and goal_complete({{}}).")
    if goal.spec.acceptance == "none":
        return f"If the generated tests are ready, call {record}, then goal_complete({{}}) in the same batch."
    last = ledger.last_verification or {}
    if (last.get("revision") == ledger.revision and last.get("test_ok") is False
            and any(command.get("status") == "failed" for command in last.get("verification", {}).get("commands", []))):
        from agent.verification.test_conflict import TEST_ONLY_GUIDANCE, is_test_only_plan
        if is_test_only_plan(goal.spec):
            return TEST_ONLY_GUIDANCE
        return "Address the current test failure, then rerun the public suite with run_tests({}) and record the fix."
    verified = has_current_full_verification(ledger)
    if public_reproduction_profile(goal.spec):
        if rejection := reproduction_rejection(goal, ledger):
            return rejection
    if requires_paired_tests(goal.spec):
        rejection = paired_test_rejection(goal, ledger)
        if rejection:
            return rejection
    if requires_project_build(goal.spec):
        checks = "run_project_command(operation='build')" if verified else (
            "run_tests({}) followed by run_project_command(operation='build')"
        )
        return f"If the patch is ready, call {record}, then {checks} in the same batch."
    if verified:
        return f"The public suite is current. If the patch is ready, call {record}."
    return (f"If the patch is ready, call run_tests({{}}), then "
            f"complete_task({arguments}, require_passing_tests=true) in the same batch.")
