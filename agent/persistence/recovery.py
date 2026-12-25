"""Contract state persisted alongside the existing side-effect journal."""
from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path

from agent.persistence.contract_identity import contract_id
from agent.runtime.plan_progress import PlanProgress
from tools.verification.run_tests import VerifyLedger


def checkpoint_state(runtime) -> dict:
    files = dict(getattr(runtime, "_checkpoint_files", {}))
    for result in runtime.executor._last_results.values():
        effect = result.metadata.get("file_effect", {})
        if result.is_error or result.metadata.get("unchanged"):
            continue
        path = effect.get("write_receipt", {}).get("path") or effect.get("path")
        if path:
            files[str(Path(path).resolve())] = None
    for path in files:
        target = Path(path)
        files[path] = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
    return {
        "contract_id": runtime._contract_identity,
        "plan_progress": runtime.goal.progress.to_dict() if runtime.goal.progress else None,
        "verification": runtime.context["verify_ledger"].snapshot(),
        "messages": list(runtime.conv_mem.messages),
        "goal_active": runtime.goal.active,
        "goal_outcome": runtime.goal.outcome,
        "goal_completion": runtime.goal.completion,
        "file_changes": dict(runtime.goal.file_changes),
        "file_changes_partial": runtime.goal.file_changes_partial,
        "recovery_uncertain": runtime.goal.recovery_uncertain,
        "summary": runtime.conv_mem._summary,
        "counters": runtime._counters(),
        "modified_files": files,
        "call_signatures": {**runtime.executor.replay_signatures,
                            **runtime.executor._request_signatures},
    }


def validate_state(runtime, snapshot: dict) -> None:
    """Validate before touching replay caches or conversation state."""
    spec = getattr(getattr(runtime, "goal", None), "spec", None)
    expected = contract_id(spec) if getattr(spec, "plan", None) is not None else None
    if snapshot.get("contract_id") != expected:
        raise ValueError("checkpoint belongs to a different task contract")
    counters = snapshot.get("counters", {})
    if not isinstance(counters, dict) or any(
        type(v) not in (int, float) or not math.isfinite(v) or v < 0
        for v in counters.values()
    ):
        raise ValueError("invalid checkpoint counters")
    if "verification" in snapshot:
        if not isinstance(snapshot["verification"], dict):
            raise ValueError("invalid verification ledger")
        VerifyLedger().restore(snapshot["verification"])
    if expected:
        state = snapshot.get("plan_progress")
        if not isinstance(state, dict) or not isinstance(state.get("completed"), list):
            raise ValueError("checkpoint has no valid plan progress")
        progress = PlanProgress.from_dict(spec.plan, state)
        from agent.runtime.script_runtime import requires_runtime
        if requires_runtime(spec) and progress.completed and (
                not progress.runtime_baseline or progress.runtime_baseline.get("profile") != spec.runtime_profile.identity
                or progress.runtime_baseline.get("image_id") != spec.runtime_profile.image_id):
            raise ValueError("checkpoint lacks matching pre-edit script failure evidence")
        if progress.current is None and snapshot.get("goal_active", True):
            # The last receipt may be journaled before goal_complete runs.
            last_id = len(spec.plan.tasks) - 1
            receipt = progress.receipts.get(str(last_id), {})
            if receipt.get("workflow") != spec.plan.tasks[last_id].workflow:
                raise ValueError("completed active plan has no final step receipt")
    if "messages" in snapshot:
        messages = snapshot["messages"]
        if not isinstance(messages, list) or any(
            not isinstance(m, dict) or m.get("role") not in ("system", "user", "assistant", "tool")
            for m in messages
        ):
            raise ValueError("checkpoint contains invalid messages")
    if "goal_active" in snapshot and type(snapshot["goal_active"]) is not bool:
        raise ValueError("invalid goal state")
    changes = snapshot.get("file_changes", {})
    if not isinstance(changes, dict) or type(snapshot.get("file_changes_partial", False)) is not bool:
        raise ValueError("invalid task file changes")
    for name, digests in changes.items():
        if (not isinstance(name, str) or not name or Path(name).anchor or ".." in Path(name).parts
                or not isinstance(digests, (tuple, list)) or len(digests) != 2
                or not isinstance(digests[1], str)
                or any(d is not None and (not isinstance(d, str) or not re.fullmatch("[0-9a-f]{64}", d))
                       for d in digests)):
            raise ValueError("invalid task file change")
    completion = snapshot.get("goal_completion")
    if completion is not None and (not isinstance(completion, dict) or not isinstance(completion.get("text"), str)):
        raise ValueError("invalid goal completion report")
    if snapshot.get("summary") is not None and not isinstance(snapshot["summary"], str):
        raise ValueError("invalid summary")
    signatures = snapshot.get("call_signatures", {})
    if not isinstance(signatures, dict) or any(
        not isinstance(v, str) or len(v) != 64 for v in signatures.values()
    ):
        raise ValueError("invalid replay signatures")


def restore_state(runtime, snapshot: dict) -> None:
    # Red conflict review state is live-only. Recovery must acquire fresh
    # execution evidence and grant a new review allowance.
    from agent.verification.test_conflict import TestConflictGuard
    runtime.goal.test_conflict_guard = TestConflictGuard()
    runtime.goal.test_conflict_evidence = None
    runtime.executor.replay_signatures = dict(snapshot.get("call_signatures", {}))
    runtime._checkpoint_files = dict(snapshot.get("modified_files", {}))
    runtime.goal.file_changes = {k: tuple(v) for k, v in snapshot.get("file_changes", {}).items()}
    runtime.goal.file_changes_partial = snapshot.get("file_changes_partial", "file_changes" not in snapshot)
    runtime.goal.recovery_uncertain = bool(snapshot.get("recovery_uncertain", False))
    if "verification" in snapshot:
        runtime.context["verify_ledger"].restore(snapshot["verification"])
        # Code or its dependencies may have changed while the process was down.
        # Retest before completion, retaining the old evidence only as history.
        if snapshot.get("contract_id"):
            runtime.context["verify_ledger"]._mark_dirty()
    if snapshot.get("plan_progress") is not None:
        runtime.goal.progress = PlanProgress.from_dict(runtime.goal.spec.plan, snapshot["plan_progress"])
    if "messages" in snapshot:
        runtime.conv_mem.messages = list(snapshot["messages"])
        runtime.conv_mem._rewrite_session()
    if "summary" in snapshot:
        from core.memory import parse_summary
        summary = snapshot["summary"]
        runtime.conv_mem._summary = summary
        runtime.conv_mem._structured = parse_summary(summary) if summary else None
    if snapshot.get("goal_active") is False:
        runtime.goal.active = False
        runtime.goal.outcome = snapshot.get("goal_outcome")
        runtime.goal.completion = snapshot.get("goal_completion")


def validate_files(snapshot: dict) -> None:
    files = snapshot.get("modified_files", {})
    if not isinstance(files, dict):
        raise ValueError("invalid modified-file manifest")
    for raw, digest in files.items():
        path = Path(raw)
        actual = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        if digest != actual:
            raise ValueError(f"checkpoint file changed outside the saved task: {raw}")


def resume_pending(runtime) -> None:
    """Finish a saved assistant/tool exchange before making another LLM request."""
    messages = runtime.conv_mem.messages
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls") or []
        if not calls:
            return
        replies = {m.get("tool_call_id") for m in messages[index + 1:]
                   if m.get("role") == "tool"}
        pending = [c for c in calls if c.get("id") not in replies]
        if pending:
            from agent.runtime.tool_call_node import ToolCallNode
            ToolCallNode(runtime.context).exec({**message, "tool_calls": pending})
        return
