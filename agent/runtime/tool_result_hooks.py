"""Record tool results and update the active goal's evidence and progress."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from agent.runtime.goal_state import GoalState
from agent.verification.test_conflict import TEST_ONLY_GUIDANCE, is_test_only_plan
from core.context import RuntimeContext
from tools.executor import ToolCall, ToolResult
from tools.verification.run_tests import VerifyLedger


def make_tool_result_hook(
    project_root: Path,
    goal: GoalState,
    ledger: VerifyLedger,
    get_runtime_context: Callable[[], RuntimeContext],
) -> Callable[[ToolCall, ToolResult], None]:
    """Build the executor callback for one Agent runtime."""

    def _observe_test_quality(call, result):
        """Optional, bounded evidence after the final green suite and receipts."""
        import time
        from agent.verification.test_quality import QUALITY_SECONDS, quality_tasks, record_quality
        from tools.verification.run_tests import RUN_TESTS_TIMEOUT
        if not quality_tasks(goal.spec):
            return
        if call.name == "run_tests":
            if result.metadata.get("verify_scope") != "full" or not result.metadata.get("test_ok"):
                return
            remaining = RUN_TESTS_TIMEOUT - result.duration_ms / 1000
        elif call.name == "complete_task" and result.metadata.get("step_receipt"):
            remaining = QUALITY_SECONDS
        else:
            return
        now = time.monotonic()
        deadline = now + min(QUALITY_SECONDS, remaining)
        ctx = get_runtime_context()
        task_deadline = ctx.get("active_closeout_deadline")
        if task_deadline is not None:
            deadline = min(deadline, task_deadline)
        from core.request_budget import request_budget
        budget = request_budget.get()
        if budget is not None and task_deadline is None:
            deadline = min(deadline, budget.deadline)
        rows, reused, changed = record_quality(goal, ledger, deadline,
                                               force=bool(call.arguments.get("force", False)),
                                               local_runner=ctx.get("public_validation_runner") is None,
                                               enabled=ctx.get("test_quality_enabled", True))
        elapsed = round((time.monotonic() - now) * 1000, 2)
        result.duration_ms += elapsed
        if rows or changed:
            result.metadata["test_quality_duration_ms"] = elapsed
        if changed:
            # Advisory experiments cannot waive unexpected changes to live inputs.
            from agent.verification.completion_summary import completion_report
            goal.recovery_uncertain = True
            goal.outcome = "blocked"
            goal.block_reason = "Workspace changed during optional quality assessment. Reconcile before continuing."
            goal.completion = completion_report(goal, ledger)
            goal.active = False
            result.metadata.update(test_ok=False, side_effect_unknown=True)
            result.content += "\n" + goal.block_reason
            return
        if rows:
            result.metadata.update(test_quality=rows, test_quality_reused=reused)
            brief = []
            for row in rows:
                score = row.get("mutation_score")
                brief.append(f"step {row['step_id']}: {row['status']}; mutation sample "
                             + (f"{row['killed']}/{row['killed'] + row['survived']} killed" if score is not None else "not scored")
                             + (f" ({row['reason']})" if row.get("reason") else ""))
            result.content += "\nAdvisory test quality (not a completion gate):\n" + "\n".join(brief)

    def _after_tool_execution(call, result):
        progress = goal.progress
        if (goal.active and progress and progress.current and progress.current.workflow == "discovery"
                and call.name in ("read", "ls") and not result.is_error):
            path = Path(call.arguments["path"])
            inspected = progress.discovery_dirs if call.name == "ls" else progress.discovery_reads
            name = path.relative_to(goal.spec.workspace_root).as_posix()
            inspected.add(name)
            if call.name == "read":
                from agent.planning.discovery_binding import observe_subject_read
                observe_subject_read(progress, goal.spec.workspace_root, name)
        if goal.active:
            goal.observe_file_change(call, result, Path(getattr(goal.spec, "workspace_root", project_root)).resolve())
        if result.metadata.get("side_effect_unknown"):
            from agent.verification.completion_summary import completion_report
            ledger._mark_dirty()
            goal.recovery_uncertain = True
            goal.outcome = "blocked"
            goal.block_reason = result.content
            goal.completion = completion_report(goal, ledger)
            goal.active = False
            return
        if (goal.active and not result.is_error and call.name in ("write", "edit")
                and getattr(goal.spec, "acceptance", None) == "buggy_regression"
                and get_runtime_context().get("pytest_output_hints", True)):
            from tools.verification.pytest_output_hints import format_hints, output_hints

            hints = output_hints(goal.spec.workspace_root, [call.arguments["path"]])
            if hints:
                result.content += "\n" + format_hints(hints)
                result.metadata["test_output_hints"] = hints
        if call.name == "run_project" and not result.is_error and goal.active and goal.progress is not None:
            if (result.metadata.get("script_runtime_stage") == "verification"
                    and result.metadata.get("script_runtime", {}).get("status") == "script_failed"):
                step_id = goal.progress.reopen_for_failed_verification()
                if step_id is not None:
                    result.metadata["reopened_step"] = step_id
                    result.content += f"\nRegistered script still fails. Repair step {step_id} reopened."
            return
        if (result.is_error or not goal.active or goal.progress is None or goal.spec.acceptance != "tests"):
            return
        if (call.name == "run_tests" or (call.name == "complete_task" and result.metadata.get("step_receipt"))) and any(
                t.test_subjects is not None for t in goal.progress.plan.tasks):
            from agent.verification.test_delivery import delivery_evidence
            result.metadata["test_delivery"] = delivery_evidence(goal, ledger, check_workspace=False)
        if call.name == "complete_task":
            _observe_test_quality(call, result)
            return
        evidence = result.metadata
        if call.name == "run_tests":
            if evidence.get("script_test_environment_blocked"):
                return  # Missing container dependencies are not a reason to edit source blindly.
            commands = evidence.get("verification", {}).get("commands", [])
            failed = bool(evidence.get("workspace_scope_violations")) or (
                evidence.get("verify_scope") == "full" and evidence.get("test_ok") is False
                and any(c.get("status") == "failed" for c in commands))
            if "paired_tests" in evidence and evidence["paired_tests"]["verdict"] != "distinguishes_change":
                failed = True
            if "public_reproduction" in evidence and evidence["public_reproduction"]["verdict"] != "resolved":
                failed = True
            check = "Full verification"
        elif call.name == "run_project_command":
            failed = evidence.get("build_ok") is False and evidence.get("exit_code", 0) != 0
            check = "Project build"
        else:
            return
        if not failed:
            if (call.name == "run_tests" and evidence.get("verify_scope") == "full" and evidence.get("test_ok")
                    and (progress.current is None or (progress.current.workflow == "verification"
                         and progress.index == len(progress.plan.tasks) - 1))):
                from agent.verification.test_delivery import delivery_rejection
                if missing := delivery_rejection(goal, ledger):
                    step_id = progress.reopen_from(missing[0])
                    if step_id is not None:
                        evidence["reopened_step"] = step_id
                        result.content += f"\n{missing[1]} Step {step_id} reopened."
                elif "structured_pairs" in evidence:
                    from agent.verification.structured_pairs import pair_rejection, reopen_pair_step
                    rejection = pair_rejection(goal, ledger)
                    if rejection:
                        step_id = reopen_pair_step(goal, ledger)
                        result.content += "\n" + rejection
                        if step_id is not None:
                            evidence["reopened_step"] = step_id
                            result.content += f" Step {step_id} reopened."
                if evidence.get("reopened_step") is None:
                    _observe_test_quality(call, result)
            return
        step_id = goal.progress.reopen_for_failed_verification()
        if step_id is not None:
            evidence["reopened_step"] = step_id
            advice = TEST_ONLY_GUIDANCE if is_test_only_plan(goal.spec) else "Fix the failure and record the affected steps before finishing."
            result.content += f"\n{check} failed. Step {step_id} is open for edits again. " + advice

    return _after_tool_execution
