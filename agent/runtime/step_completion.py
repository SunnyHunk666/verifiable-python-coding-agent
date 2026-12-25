"""Register discovery and delivery receipts and advance the active plan step."""
from __future__ import annotations

import hashlib
from typing import Any

from agent.planning.creation_scope import creation_scope_hint, validate_created_delivery, validate_creation_paths
from agent.planning.task_plan import requires_changed_artifact
from agent.safety.task_scope import _located_path, scope_for
from agent.verification.completion_gate import (
    _has_current_verification,
    _regression_rejection,
    can_auto_complete,
    has_current_full_verification,
    paired_test_rejection,
    requires_checked_submission,
    requires_paired_tests,
    verification_rejection,
)


def make_complete_task_tool(goal: Any, ledger: Any):
    from tools.builtins.tool_def import Tool, ToolOutput

    def complete_task(step_id: int, artifacts: list[str] | None = None, evidence: str = "",
                      require_passing_tests: bool = False, write_paths: list[str] | None = None,
                      subject_paths: list[str] | None = None):
        progress = goal.progress
        if not goal.active or progress is None:
            return "No active task plan"
        if type(step_id) is not int:
            return "step_id must be an integer"
        if step_id in progress.completed:
            if requires_checked_submission(goal.spec):
                rejection = verification_rejection(goal, ledger, check_build=False)
                if rejection:
                    progress.reopen_for_failed_verification()
                    return rejection
            return ToolOutput("Step already completed; plan was not advanced again.",
                              {"step_receipt": progress.receipts.get(str(step_id), {}), "idempotent": True})
        if step_id != progress.index:
            return f"Cannot skip steps. Current step_id={progress.index}."
        if progress.current is None:
            return "All plan steps are already recorded."
        if type(require_passing_tests) is not bool:
            return "require_passing_tests must be a boolean."
        if require_passing_tests and not has_current_full_verification(ledger):
            if progress.current.workflow == "discovery":
                return ToolOutput("Discovery only registers paths. Omit require_passing_tests; verify the delivered code in later steps.",
                                  {"step_rejection": {"code": "discovery_verification_not_ready"}})
            return "Step remains open. Run the full suite successfully before recording this step."
        task = progress.current
        if task.workflow == "discovery":
            from agent.runtime.script_runtime import baseline_rejection
            if rejection := baseline_rejection(goal, ledger):
                return rejection
            if goal.spec.source != "web_structured" or progress.index + 1 >= len(progress.plan.tasks):
                return "Discovery requires a structured plan with a dependent mutation step."
            discovery_call = f"Use complete_task(step_id={step_id}, write_paths=[...], evidence='why these paths address the next step')."
            if artifacts:
                return ToolOutput("Discovery registers proposed write paths, not changed artifacts. Omit artifacts or pass []. " + discovery_call,
                                  {"step_rejection": {"code": "discovery_artifacts_not_allowed"}})
            if not isinstance(write_paths, list) or not write_paths:
                return ToolOutput("Discovery requires a nonempty write_paths list of exact workspace-relative Python paths. " + discovery_call,
                                  {"step_rejection": {"code": "discovery_write_paths_required"}})
            if not isinstance(evidence, str) or not evidence.strip():
                return ToolOutput("Discovery requires nonempty evidence explaining the target selection. " + discovery_call,
                                  {"step_rejection": {"code": "discovery_evidence_required"}})
            following = progress.plan.tasks[progress.index + 1]
            if not following.mutating or following.target_file or progress.index not in following.depends_on:
                return "Discovery requires a dependent step with an unbound target."
            if subject_paths is not None and following.workflow != "test_generation":
                return "subject_paths is only for disambiguating a test subject during test discovery."
            bound = None
            stage_scope = None
            try:
                try:
                    validate_creation_paths(following, write_paths)
                except ValueError as exc:
                    return ToolOutput(f"[scope] {exc}", {"step_rejection": {"code": "creation_scope_violation"}})
                for raw in write_paths:
                    path = _located_path(goal.spec, following, raw)
                    if following.workflow == "test_generation":
                        known = progress.reopened_test_paths.get(str(step_id), {}).get(raw)
                        existing_ok = (known is not None and path.is_file()
                                       and hashlib.sha256(path.read_bytes()).hexdigest() == known)
                        if (path.exists() and not existing_ok) or not any(p.endswith(".py") for p in progress.discovery_reads):
                            raise ValueError("Read the tested module and select a new test file.")
                    elif following.operation == "create":
                        parent = path.parent.relative_to(goal.spec.workspace_root).as_posix()
                        if path.exists() or parent not in progress.discovery_dirs:
                            raise ValueError("Inspect the destination directory with ls and select a new module name.")
                    elif raw not in progress.discovery_reads:
                        raise ValueError("Read each proposed implementation file first.")
                if task.target_file and task.target_file not in progress.discovery_reads:
                    raise ValueError("Read the named subject before registering paths.")
                if following.test_subjects is not None:
                    missing = {s.file for s in following.test_subjects if s.file} - progress.discovery_reads
                    if missing:
                        raise ValueError("Read every named test subject before registering paths: " + ", ".join(sorted(missing)))
                if following.workflow == "test_generation":
                    from agent.planning.discovery_binding import resolve_bound_subjects
                    try:
                        bound = resolve_bound_subjects(progress, progress.index + 1, goal.spec.workspace_root, subject_paths)
                    except (ValueError, OSError, RuntimeError) as exc:
                        return ToolOutput(f"[scope] {exc}", {"step_rejection": {"code": "discovery_subject_unbound"}})
                if following.workflow in ("bugfix", "feature") and following.operation == "modify":
                    from agent.planning.stage_scope import bind_stage_scope
                    try:
                        stage_scope = bind_stage_scope(progress, progress.index+1, goal.spec.workspace_root, write_paths)
                    except (ValueError, OSError, RuntimeError) as exc:
                        return ToolOutput(f"[scope] {exc}", {"step_rejection": {"code": "discovery_stage_scope_conflict"}})
                # A rewind of a paired implementation cannot change the file
                # underlying an already-captured pre-edit snapshot.
                captured = progress.implementation_baselines.get(str(progress.index + 1), {})
                if captured and not set(captured) <= set(write_paths):
                    raise ValueError("A reopened implementation must retain its captured pre-edit targets.")
            except (ValueError, OSError, RuntimeError) as exc:
                return f"[scope] {exc}"
            receipt = {"step_id": step_id, "workflow": "discovery", "write_paths": list(dict.fromkeys(write_paths)),
                       "inspected": sorted(progress.discovery_reads), "evidence": evidence[:2000]}
            if progress.discovery_dirs:
                receipt["inspected_dirs"] = sorted(progress.discovery_dirs)
            if bound:
                receipt.update(bound)
            if stage_scope is not None:
                receipt["stage_scope"] = stage_scope
            progress.receipts[str(step_id)] = receipt
            progress.advance()
            progress.discovery_reads.clear()
            progress.discovery_dirs.clear()
            progress.discovery_read_digests.clear()
            subject_hint = (" Bound test subjects: " + ", ".join(s['file'] + ("::" + s['symbol'] if s['symbol'] else "") for s in bound['bound_test_subjects']) + ".") if bound else ""
            return ToolOutput(f"Registered {receipt['write_paths']}. Next step_id={progress.index}: {following.workflow}. "
                              f"Edit only the registered paths, then submit the changed artifacts with "
                              f"complete_task(step_id={progress.index}, artifacts=[...]); omit write_paths." + subject_hint,
                              {"step_receipt": receipt})
        if write_paths is not None or subject_paths is not None:
            return "write_paths and subject_paths can only be registered at a discovery step."
        if task.workflow == "test_generation":
            from agent.planning.discovery_binding import subject_binding_rejection
            if rejection := subject_binding_rejection(progress, progress.index, goal.spec.workspace_root):
                return ToolOutput(f"[scope] {rejection}", {"step_rejection": {"code": "test_subject_binding_stale"}})
        if task.workflow == "verification":
            from agent.runtime.script_runtime import runtime_rejection
            if rejection := runtime_rejection(goal, ledger):
                return rejection
            ready = (True if goal.spec.acceptance == "script_runtime" else has_current_full_verification(ledger) if goal.spec.acceptance == "tests"
                     else _has_current_verification(ledger))
            if not ready:
                if requires_checked_submission(goal.spec):
                    progress.reopen_for_failed_verification()
                return "Run the required tests for the current revision before completing verification."
            if progress.index == len(progress.plan.tasks) - 1:
                from agent.verification.structured_pairs import pair_rejection
                if rejection := pair_rejection(goal, ledger):
                    return rejection
        artifacts = artifacts or []
        if not isinstance(artifacts, list) or not all(isinstance(p, str) for p in artifacts):
            return "artifacts must be a list of file paths"
        if task.mutating and not artifacts:
            return "List the implementation or test files you created or changed."
        scope = scope_for(goal.spec, task, progress)
        digests = {}
        try:
            for raw in artifacts:
                path = scope.resolve(raw)
                if not path.is_file() or not scope.permits(path, write=task.mutating):
                    return "Artifact is missing or outside this step's scope."
                if task.workflow == "test_generation" and path.relative_to(scope.root).parts[0] == "_scratch":
                    return "Scratch probes do not satisfy requested project tests."
                digests[str(path.relative_to(scope.root))] = hashlib.sha256(path.read_bytes()).hexdigest()
        except (ValueError, OSError):
            return "Invalid artifact path"
        changed = progress.changed_artifacts(digests)
        if task.creation_scope is not None and task.creation_scope.file_count is not None:
            try:
                validate_created_delivery(progress, step_id, changed)
            except ValueError as exc:
                return ToolOutput(f"[scope] {exc}", {"step_rejection": {"code": "creation_delivery_count"}})
        if requires_changed_artifact(task) and not changed:
            return "No changed artifact for this step. Use write or edit and list a file that differs from its baseline."
        test_nodes = None
        if task.test_subjects is not None and goal.spec.acceptance == "tests":
            from agent.verification.test_delivery import submitted_nodes
            test_nodes, rejection = submitted_nodes(progress, scope.root, changed)
            if rejection:
                return ToolOutput(rejection.message, {"step_rejection": {"code": rejection.code,
                                    "functions": list(rejection.functions)}})
        if (requires_checked_submission(goal.spec) or
                (require_passing_tests and goal.spec.acceptance == "tests" and ledger.workspace_evidence is not None)):
            rejection = verification_rejection(goal, ledger, check_build=False)
            if not rejection and task.mutating and requires_paired_tests(goal.spec):
                rejection = paired_test_rejection(goal, ledger, digests)
            if rejection:
                progress.reopen_for_failed_verification()
                return rejection
        if goal.spec.acceptance == "buggy_regression":
            rejection = _regression_rejection(goal, ledger, digests)
            if rejection:
                return rejection
        receipt = {"step_id": step_id, "workflow": task.workflow, "artifacts": digests,
                   "changed_artifacts": changed,
                   "evidence": str(evidence)[:2000], "revision": ledger.revision}
        if test_nodes is not None:
            receipt["test_nodes"] = test_nodes
        progress.advance()
        progress.receipts[str(step_id)] = receipt
        if (progress.current is None or (progress.index == len(progress.plan.tasks) - 1
                                        and progress.current.workflow == "verification")) and goal.spec.acceptance == "tests" and has_current_full_verification(ledger):
            from agent.verification.test_delivery import delivery_rejection
            if missing := delivery_rejection(goal, ledger, check_workspace=True):
                progress.reopen_from(missing[0])
                return ToolOutput(f"{missing[1]} Step {missing[0]} reopened.", {"reopened_step": missing[0],
                                         "step_rejection": {"code": "test_delivery_evidence"}})
        following = (f"Next step_id={progress.index}: {progress.current.workflow}."
                     if progress.current else "All steps recorded.")
        if progress.current and progress.current.workflow == "discovery":
            following += (f" Read-only discovery: inspect the relevant source/directory, then use "
                          f"complete_task(step_id={progress.index}, write_paths=[...], evidence='why these paths address the next step'). "
                          "Omit artifacts and require_passing_tests. Do not edit before registration.")
            from agent.planning.discovery_binding import binding_hint
            if progress.index+1 < len(progress.plan.tasks) and (hint := binding_hint(progress, progress.index+1)):
                following += " " + hint
            from agent.planning.stage_scope import stage_scope_hint
            if progress.index+1 < len(progress.plan.tasks) and (hint := stage_scope_hint(progress, progress.index+1)):
                following += " " + hint
            if progress.index+1 < len(progress.plan.tasks) and (hint := creation_scope_hint(progress.plan.tasks[progress.index+1])):
                following += " " + hint
        auto_finish = can_auto_complete(goal, ledger)
        if auto_finish:
            following += " The full suite is already passing. The runtime will finish after this tool batch if verification stays valid."
        elif progress.current is None:
            following += " Call goal_complete to finish the goal."
        from agent.verification.structured_pairs import final_stage, pair_rejection
        pending_pair = pair_rejection(goal, ledger) if final_stage(progress) else None
        if pending_pair:
            following += " " + pending_pair
        elif not auto_finish and (not progress.current or progress.current.workflow != "discovery") and _has_current_verification(ledger) and (
            goal.spec.acceptance != "tests" or has_current_full_verification(ledger)
        ):
            following += (" Verification for the current revision is already passing. "
                          "Do not rerun tests merely to advance a plan step; reuse it with complete_task or goal_complete. "
                          "Run again after changes or when a different verification target is needed.")
        if task.mutating:
            status = f"Step {step_id} artifacts submitted."
            if goal.spec.acceptance == "tests" and not has_current_full_verification(ledger):
                status += " Current revision awaits full public verification."
        else:
            status = f"Step {step_id} recorded."
        return ToolOutput(f"{status} {following}", {"step_receipt": receipt})

    def recorded_complete_task(*args, **kwargs):
        progress = goal.progress
        before = progress.index if progress else None
        result = complete_task(*args, **kwargs)
        metadata = dict(getattr(result, "metadata", {}) or {})
        after = goal.progress.index if goal.progress else None
        if "step_receipt" not in metadata:
            details = {"code": "step_not_accepted", **metadata.get("step_rejection", {}),
                       "reason": str(result), "requested_step_id": kwargs.get("step_id", args[0] if args else None),
                       "step_before": before, "step_after": after, "revision": getattr(ledger, "revision", None)}
            metadata["step_rejection"] = details
            if before is not None and after is not None and after < before:
                metadata["reopened_step"] = after
        return ToolOutput(str(result), metadata)

    return Tool("complete_task", "Complete the current plan step. Discovery: supply exact write_paths and nonempty evidence; "
                "omit artifacts (or use []) and require_passing_tests. This registers scope for the immediately following step, not a file change. "
                "Mutation: submit changed artifacts, never write_paths. Final acceptance is checked by goal_complete. "
                "For final test acceptance, batch run_tests({}) first, then ordered complete_task calls "
                "with require_passing_tests=true. If verification fails, those steps remain open for edits. "
                "For structured paired plans, register all mutation steps first, then run_tests({}) to compare versions. "
                "Idempotent for an already completed step_id.",
                {"type": "object", "properties": {"step_id": {"type": "integer"},
                 "artifacts": {"type": "array", "items": {"type": "string"},
                               "description": "Submitted artifacts for mutation steps. Omit or leave empty during discovery."},
                 "write_paths": {"type": "array", "items": {"type": "string"},
                                 "description": "Discovery only: exact paths proposed for the next edit step."},
                 "subject_paths": {"type": "array", "items": {"type": "string"},
                                   "description": "Test discovery only, when ambiguous: select actual implementation files read in this step. Do not use these as write_paths."},
                 "evidence": {"type": "string", "description": "During discovery, explain why the proposed write paths serve the next step."},
                 "require_passing_tests": {"type": "boolean", "default": False,
                                           "description": "Record a delivery step only if the current full suite passed. Omit during discovery."}},
                 "required": ["step_id"]}, recorded_complete_task, parallelism="exclusive")
