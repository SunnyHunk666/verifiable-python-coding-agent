"""Request goal completion or blocking from current runtime evidence."""
from __future__ import annotations

import time

from agent.verification.test_conflict import TEST_ONLY_GUIDANCE, is_test_only_plan
from core.context import RuntimeContext
from tools.executor import ToolCall
from tools.git_tools import auto_commit_enabled


def _review_test_conflict(ctx: RuntimeContext, call_id: str) -> bool:
    """Review at model-response boundaries, never in the middle of a tool batch."""
    from agent.verification.test_conflict import REVIEW_ROUNDS, conflict_reason
    goal = ctx.get("goal")
    if goal is None or not goal.active or not is_test_only_plan(goal.spec):
        return False
    action, evidence = goal.test_conflict_guard.observe(goal, ctx.get("verify_ledger"))
    if action is None:
        return False
    collector = ctx.get("metrics_collector")
    if action == "review":
        remaining = REVIEW_ROUNDS - goal.test_conflict_guard.review_rounds
        ctx["conv_mem"].add_message({"role": "system", "content":
            "[Runtime] " + conflict_reason(evidence) + " " + TEST_ONLY_GUIDANCE +
            f" You have {remaining} review turn(s) before automatic blocked closeout if the same failed workspace remains unchanged. "
            "Do not rerun an unchanged suite merely to repeat the failure. If a test is wrong, edit it and revalidate."})
        if collector is not None and hasattr(collector, "record_runtime_event_step"):
            collector.record_runtime_event_step({"kind": "test_conflict_review", "step_id": evidence["step_id"],
                "revision": evidence["revision"], "failed_count": evidence["failed_count"],
                "review_rounds": goal.test_conflict_guard.review_rounds})
        return False
    return _block_current_test_conflict(ctx, call_id, evidence, cause="review_limit")


def _close_test_conflict_after_model_failure(ctx: RuntimeContext, call_id: str, error_type: str) -> bool:
    """A failed request cannot finish review; close only a previously observed, still-current red episode."""
    from agent.verification.test_conflict import current_test_conflict, conflict_key
    goal = ctx.get("goal")
    if goal is None or not goal.active:
        return False
    deadline = ctx.get("closeout_deadline")
    if deadline is not None and time.monotonic() >= deadline:
        return False
    evidence = current_test_conflict(goal, ctx.get("verify_ledger"))
    if evidence is None or goal.test_conflict_guard.key != conflict_key(evidence):
        return False
    # No model review response was delivered. Do not increment its allowance
    # or claim it was exhausted; this is a distinct cause of the same red block.
    evidence["review_rounds"] = goal.test_conflict_guard.review_rounds
    return _block_current_test_conflict(ctx, call_id, evidence, cause="model_request_failure", error_type=error_type)


def _block_current_test_conflict(ctx: RuntimeContext, call_id: str, evidence: dict, *, cause: str,
                                 error_type: str | None = None) -> bool:
    from agent.verification.test_conflict import conflict_reason
    goal = ctx["goal"]
    collector = ctx.get("metrics_collector")
    goal.test_conflict_evidence = {**evidence, "trigger": "unchanged_test_failure", "closeout_cause": cause}
    if error_type is not None:
        goal.test_conflict_evidence["model_error_type"] = error_type
    reason = conflict_reason(evidence)
    if cause == "model_request_failure":
        reason += " Model request failed during review; further review could not be completed."
    result = ctx["tool_executor"].execute(ToolCall("runtime-test-conflict:" + call_id, "goal_complete",
        {"status": "blocked", "reason": reason}))
    terminal = not goal.active and goal.outcome == "blocked"
    if collector is not None and hasattr(collector, "record_runtime_event_step"):
        collector.record_runtime_event_step({"kind": "test_conflict_closeout", "status": "blocked" if terminal else "rejected",
            "step_id": evidence["step_id"], "failed_count": evidence["failed_count"],
            "review_rounds": evidence["review_rounds"], "closeout_cause": cause, "model_error_type": error_type,
            "completion_gate": result.metadata.get("completion_gate")})
    if terminal:
        print(f"  [Runtime] {result.content}")
        ctx["conv_mem"].add_message({"role": "system", "content": result.content})
    else:
        goal.test_conflict_evidence = None
    return terminal


def _finish_verified_goal(ctx: RuntimeContext, call_id: str, *, trigger: str) -> bool:
    from agent.verification.completion_gate import can_auto_complete

    goal = ctx["goal"]
    if not can_auto_complete(goal, ctx.get("verify_ledger")):
        return False
    executor = ctx["tool_executor"]
    # Use the explicit completion gate and its workspace verification.
    if auto_commit_enabled():
        result = executor.execute(ToolCall("runtime-finish:" + call_id, "goal_complete", {}))
        finish = result.content
    else:
        result = executor.tool_map["goal_complete"].execute()
        finish = result
    collector = ctx.get("metrics_collector")
    if collector is not None and hasattr(collector, "record_runtime_event_step"):
        gate = getattr(result, "metadata", {}).get("completion_gate")
        if gate:
            collector.record_runtime_event_step({"kind": "automatic_completion", "trigger": trigger,
                                                 "tool_call_id": call_id, "completion_gate": gate})
    if not goal.active and goal.outcome == "done":
        goal.completion["trigger"] = trigger
        print(f"  [Runtime] {finish}")
        return True
    if finish:
        ctx["conv_mem"].add_message({"role": "system", "content": str(finish)})
    return False
