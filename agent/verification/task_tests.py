"""Bind run_tests to the active goal and its verification policy."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from agent.runtime.goal_state import GoalState
from core.context import RuntimeContext
from memory import MemoryManager
from tools.builtins.tool_def import Tool
from tools.verification.run_tests import VerifyLedger, make_run_tests_tool


def make_task_run_tests_tool(
    project_root: Path,
    goal: GoalState,
    ledger: VerifyLedger,
    get_runtime_context: Callable[[], RuntimeContext],
    memory_manager: MemoryManager,
) -> Tool:
    """Create the tool and read the runtime context when it is called."""
    run_tests_tool = make_run_tests_tool(project_root, ledger)

    def _run_current_tests(**kwargs):
        import time
        from agent.verification.completion_gate import public_reproduction_profile, requires_paired_tests
        from tools.verification.run_tests import RUN_TESTS_TIMEOUT
        from tools.verification.verification_cache import runtime_excludes
        from agent.verification.structured_pairs import requires_structured_pairs, final_stage, record_structured_pairs

        ctx = get_runtime_context()
        contracted = getattr(goal.spec, "plan", None) is not None
        root = goal.spec.workspace_root if contracted else project_root
        exclude = runtime_excludes(ctx, memory_manager)
        allows_write = None
        if contracted:
            from agent.safety.task_scope import scope_for
            progress = goal.progress
            task = progress.current if progress is not None else None
            scope = scope_for(goal.spec, task, progress)

            def allows_write(path):
                return (progress is None or task is not None) and scope.permits(path, write=True)

        public_runner = ctx.get("public_validation_runner")
        if contracted and goal.spec.acceptance == "buggy_regression" and public_runner is None:
            raise RuntimeError("The isolated regression runner is unavailable.")
        runner = public_runner
        deadline = ctx.get("active_closeout_deadline")
        from agent.runtime.script_runtime import requires_runtime, script_test_runner
        script_test_events = []
        if contracted and requires_runtime(goal.spec):
            limit = time.monotonic() + RUN_TESTS_TIMEOUT
            deadline = min(limit, deadline) if deadline is not None else limit
            public_runner = script_test_runner(goal, lambda: runtime_excludes(ctx, memory_manager), deadline, script_test_events)
            runner = public_runner
        paired = contracted and requires_paired_tests(goal.spec)
        reproduce = contracted and public_reproduction_profile(goal.spec)
        structured_pair = contracted and requires_structured_pairs(goal.spec) and final_stage(goal.progress)
        if paired or reproduce or structured_pair:
            limit = time.monotonic() + RUN_TESTS_TIMEOUT
            deadline = min(limit, deadline) if deadline is not None else limit
            if (paired or reproduce) and public_runner is None:
                raise RuntimeError("Registered repository verification requires the isolated public runner")
        if deadline is not None and public_runner is not None:
            from core.request_budget import closeout_command_timeout

            def bounded_runner(command, cwd, timeout):
                return public_runner(command, cwd, closeout_command_timeout(timeout, deadline))

            runner = bounded_runner
        elif deadline is not None:
            from core.request_budget import closeout_command_timeout
            from tools.verification.verify import _subprocess_runner

            def bounded_local_runner(command, cwd, timeout):
                return _subprocess_runner(command, cwd, closeout_command_timeout(timeout, deadline), observe_pytest=True)

            runner = bounded_local_runner
        verification_started = time.monotonic()
        result = make_run_tests_tool(root, ledger, reuse=contracted, bind_workspace=contracted, exclude=exclude,
                                   allows_write=allows_write,
                                   namespace=str(goal.generation),
                                   default_paths=ctx.get("public_validation_paths", ()),
                                   run_command=runner).execute(**kwargs)
        if isinstance(getattr(result, "metadata", None), dict):
            result.metadata["ordinary_verification_duration_ms"] = round((time.monotonic() - verification_started) * 1000, 2)
        if script_test_events:
            from tools.builtins.tool_def import ToolOutput
            blocked = any(e["status"] not in ("passed", "script_failed") for e in script_test_events)
            uncertain = any(e["status"] in ("inputs_changed", "cleanup_unconfirmed") for e in script_test_events)
            result = ToolOutput(str(result) + ("\nRegistered container test environment unavailable; do not edit source blindly." if blocked else ""),
                                {**result.metadata, "script_test_runs": script_test_events,
                                 "script_test_environment_blocked": blocked,
                                 "side_effect_unknown": uncertain or result.metadata.get("side_effect_unknown", False)})
        if paired and result.metadata.get("verify_scope") == "full":
            paired_started = time.monotonic()
            from tools.verification.implementation_evidence import record_paired_tests
            result = record_paired_tests(result, goal, ledger, ctx.get("paired_test_runner"), deadline, kwargs.get("force", False))
            if "paired_tests" in result.metadata:
                result.metadata["paired_verification_duration_ms"] = round((time.monotonic() - paired_started) * 1000, 2)
        if reproduce and result.metadata.get("verify_scope") == "full":
            from tools.verification.reproduction_evidence import record_reproduction
            result = record_reproduction(result, goal, ledger, ctx.get("public_reproduction_runner"), deadline, kwargs.get("force", False))
        if structured_pair and result.metadata.get("verify_scope") == "full":
            paired_started = time.monotonic()
            result = record_structured_pairs(result, goal, ledger, deadline, kwargs.get("force", False),
                                             local_runner=public_runner is None)
            if "structured_pairs" in result.metadata:
                result.metadata["paired_verification_duration_ms"] = round((time.monotonic() - paired_started) * 1000, 2)
        if contracted and getattr(goal.spec, "requirement_checks", ()):
            from agent.verification.requirement_evidence import requirement_evidence
            from tools.builtins.tool_def import ToolOutput
            evidence = [r for r in requirement_evidence(goal, ledger, check_workspace=False) if r["checks"]]
            brief = "\n".join(f"step {r['step_id']} requirement {r['requirement_id']}: {r['status']}"
                              for r in evidence)
            result = ToolOutput(str(result) + "\nRequired behavior evidence:\n" + brief,
                                {**result.metadata, "requirement_evidence": evidence})
        if contracted and goal.spec.acceptance == "buggy_regression":
            from tools.builtins.tool_def import ToolOutput
            from tools.verification.pytest_output_hints import format_hints, output_hints
            from tools.verification.regression_evidence import observed_regression
            from tools.verification.run_tests import _parse_paths

            files = [(Path(root) / p).resolve().relative_to(root).as_posix() for p in _parse_paths(kwargs["paths"])]
            probe = observed_regression(result.metadata, files)
            feedback = {"all_passed": "All generated tests passed on the buggy version. Revise the reproduction.",
                        "call_failed": "A generated test body failed. Check that its failure matches the issue."}
            message = feedback.get(probe["status"], "Missing usable test-body evidence. Inspect collection and fixtures.")
            metadata = {**result.metadata, "buggy_regression": probe}
            if ctx.get("behavior_profile") and probe["status"] in ("call_failed", "all_passed"):
                from tools.verification.behavior_review import compare_behaviors, receipt_inventory
                seed = goal.progress.behavior_baseline or {"witnesses": {}, "files": []}
                current = receipt_inventory(metadata)
                if not set(seed["files"]).issubset(files):
                    current["complete"] = False
                rows = compare_behaviors(seed, current, goal.spec.required_behaviors)
                metadata["behavior_review"] = rows
                if ledger.last_verification is not None:
                    ledger.last_verification["behavior_review"] = rows
                if rows:
                    message += "\nPublic behavior evidence: " + ", ".join(f"{r['id']}={r['status']}" for r in rows)
            hints = output_hints(root, files) if ctx.get("pytest_output_hints", True) else []
            if hints:
                metadata["test_output_hints"] = hints
                message += "\n" + format_hints(hints)
            return ToolOutput(message + "\n" + result, metadata)
        if contracted and ctx.get("show_submission_hint", True):
            from agent.verification.closeout_guard import with_submission_hint
            return with_submission_hint(result, goal, ledger)
        return result

    run_tests_tool.fn = _run_current_tests
    return run_tests_tool
