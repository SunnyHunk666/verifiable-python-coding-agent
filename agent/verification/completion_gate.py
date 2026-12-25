"""Validate current task evidence for explicit and automatic completion."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any


def has_current_full_verification(ledger: Any) -> bool:
    if ledger is None:
        return False
    evidence = ledger.last_verification or {}
    return (not ledger.dirty and ledger.green_scope == "full"
            and ledger.verified_revision == ledger.revision
            and evidence.get("test_ok") is True and evidence.get("verify_scope") == "full"
            and evidence.get("revision") == ledger.revision)


def _has_current_verification(ledger: Any) -> bool:
    return (ledger is not None and not ledger.dirty and ledger.green_scope != "none"
            and ledger.verified_revision == ledger.revision)


def requires_project_build(spec: Any) -> bool:
    plan = getattr(spec, "plan", None)
    return bool(plan and plan.tasks and spec.acceptance == "tests"
                and plan.tasks[-1].workflow == "verification"
                and "project_build" in plan.tasks[-1].constraints)


def requires_paired_tests(spec: Any) -> bool:
    plan = getattr(spec, "plan", None)
    return bool(plan and plan.tasks and spec.acceptance == "tests"
                and "paired_tests" in plan.tasks[-1].constraints)


def public_reproduction_profile(spec):
    plan = getattr(spec, "plan", None)
    if plan and plan.tasks and spec.acceptance == "tests":
        return next((c.removeprefix("public_repro:") for c in plan.tasks[-1].constraints
                     if c.startswith("public_repro:")), None)


def requires_checked_submission(spec):
    return requires_paired_tests(spec) or bool(public_reproduction_profile(spec))


def reproduction_rejection(goal, ledger):
    evidence = getattr(ledger, "public_reproduction", None) or {}
    bound = getattr(ledger, "workspace_evidence", None)
    if (not bound or bound[0] != Path(goal.spec.workspace_root).resolve() or bound[3] != str(goal.generation)
            or evidence.get("profile") != public_reproduction_profile(goal.spec)
            or evidence.get("revision") != ledger.revision or evidence.get("generation") != goal.generation
            or evidence.get("workspace") != bound[1]):
        return "Run run_tests({}) to check the public reproduction for this revision."
    if evidence.get("verdict") != "resolved":
        return f"Public reproduction: {evidence.get('verdict')}. Inspect the actual result before submitting."
    if (evidence.get("base", {}).get("status") != "reported_bug"
            or evidence.get("current", {}).get("status") != "expected_behavior"):
        return "Run the public reproduction again to record both execution outcomes."
    return None


def paired_test_rejection(goal, ledger, artifacts=None):
    evidence = getattr(ledger, "paired_tests", None) or {}
    binding = getattr(ledger, "workspace_evidence", None)
    if (not binding or binding[0] != Path(goal.spec.workspace_root).resolve()
            or binding[3] != str(goal.generation) or evidence.get("generation") != goal.generation
            or evidence.get("revision") != ledger.revision or evidence.get("workspace") != binding[1]):
        return "Run run_tests({}) to compare the new tests on both implementations at the current revision."
    verdict = evidence["verdict"]
    if verdict != "distinguishes_change":
        advice = {"passes_both": "The new tests pass on the original implementation too. Exercise the changed behavior.",
                  "missing_artifacts": "Deliver a changed implementation and a new regression test file.",
                  "unusable_execution": "Inspect pytest collection, fixtures and test-body execution on both versions.",
                  "both_failed": "The new tests fail on both versions. Inspect the submitted implementation and assertions.",
                  "submission_regressed": "A new test fails on the submitted implementation.",
                  "outside_contract": "Restore files outside the configured implementation and new-test scope."}
        return f"Paired test evidence ({verdict}). " + advice.get(verdict, "Inspect the comparison and rerun run_tests({}).")
    if artifacts is not None and {Path(p).as_posix(): h for p, h in artifacts.items()} != evidence["artifacts"]:
        return "Register all compared implementation and test files together at their current contents."
    return None


def can_run_project_build(goal: Any) -> bool:
    return (goal.active and not goal.recovery_uncertain and requires_project_build(goal.spec)
            and goal.progress is not None and goal.progress.index >= len(goal.progress.plan.tasks) - 1)


def has_current_project_build(goal: Any, ledger: Any) -> bool:
    tested = getattr(ledger, "workspace_evidence", None)
    return bool(tested and ledger.project_build_evidence == (str(goal.generation), ledger.revision, tested[1]))


def completion_rejection(goal: Any, ledger: Any, *, check_workspace: bool = True) -> str | None:
    """Check the same contract for explicit completion and automatic completion."""
    progress = goal.progress
    if progress is None:
        return "Plan progress is unavailable."
    if progress.current is not None and (
        progress.current.workflow != "verification" or progress.index != len(progress.plan.tasks) - 1
    ):
        if public_reproduction_profile(goal.spec) and getattr(ledger, "public_reproduction", None):
            if rejection := reproduction_rejection(goal, ledger):
                return rejection
        if requires_paired_tests(goal.spec) and getattr(ledger, "paired_tests", None):
            rejection = paired_test_rejection(goal, ledger)
            if rejection:
                return rejection
        return (f"Plan unfinished: step_id={progress.index} ({progress.current.workflow}). "
                "Use complete_task to record the current step before finishing.")
    rejection = verification_rejection(goal, ledger, check_workspace=check_workspace)
    if rejection:
        return rejection
    from agent.verification.test_delivery import delivery_rejection
    missing = delivery_rejection(goal, ledger, check_workspace=False)
    if missing:
        return missing[1]
    from agent.verification.structured_pairs import pair_rejection
    return pair_rejection(goal, ledger)


def _regression_rejection(goal, ledger, artifacts, *, check_workspace=True):
    from tools.verification.regression_evidence import observed_regression
    from tools.verification.verification_cache import fingerprint

    receipt = ledger.last_verification or {}
    bound = ledger.observed_workspace
    instruction = "Run run_tests with paths naming all newly written test files on the buggy workspace, then submit them."
    if (not bound or receipt.get("revision") != ledger.revision or receipt.get("verify_scope") != "targeted"
            or bound[0] != Path(goal.spec.workspace_root).resolve() or bound[3] != str(goal.generation)):
        return instruction
    if check_workspace and fingerprint(bound[0], bounded=False, exclude=bound[2]) != bound[1]:
        ledger._mark_dirty()
        return "The tested workspace has changed. " + instruction
    digests = {}
    try:
        for name, baseline in goal.progress.artifact_baselines.items():
            path = bound[0] / name
            if not goal.spec.file_policy.allows_write(Path(name)):
                continue
            if not path.resolve().is_relative_to(bound[0]):
                return "A regression artifact resolves outside the workspace."
            if path.is_file():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                if digest != baseline:
                    digests[Path(name).as_posix()] = digest
    except (OSError, RuntimeError):
        return "Could not check the generated regression artifacts."
    if digests != {Path(name).as_posix(): digest for name, digest in artifacts.items()}:
        return "List and run all changed regression test files together before submission."
    evidence = observed_regression(receipt, digests)
    if evidence["status"] == "all_passed":
        return "All generated tests passed on the known buggy version. Check the reproduction and its assertion, then rerun."
    if evidence["status"] != "call_failed":
        return f"Generated tests lack a usable test-body failure ({evidence['status']}). " + instruction
    if required := getattr(goal.spec, "required_behaviors", ()):
        from tools.verification.behavior_review import receipt_inventory
        observed = receipt_inventory(receipt)["witnesses"]
        missing = [key for key in required if key not in observed]
        if missing:
            return ("Public execution has no current witness for required behaviors: " + ", ".join(missing)
                    + ". This profile observes an in-process pytester run and its assert_outcomes check. "
                    "Inspect the scenario and its assertion. " + instruction)
    return None


def verification_rejection(goal: Any, ledger: Any, *, check_workspace: bool = True, check_build: bool = True) -> str | None:
    """Check acceptance evidence independently of the plan cursor."""
    if goal.recovery_uncertain:
        return "Recovery has unknown side effects. Reconcile the workspace before completing."
    acceptance = goal.spec.acceptance
    from agent.runtime.script_runtime import runtime_rejection
    if acceptance == "script_runtime":
        return runtime_rejection(goal, ledger, check_workspace=check_workspace)
    if acceptance == "buggy_regression":
        return _regression_rejection(goal, ledger, goal.progress.receipts.get("0", {}).get("artifacts", {}),
                                     check_workspace=check_workspace)
    if acceptance == "tests" and not has_current_full_verification(ledger):
        return "Run run_tests({}) for the full suite at the current revision before completing."
    if acceptance not in ("tests", "none") and not _has_current_verification(ledger):
        return "The current revision requires passing verification before completing."
    if acceptance != "none":
        if ledger.workspace_evidence is None:
            return "Run verification again to record the tested workspace inputs."
        root, expected, exclude, namespace = ledger.workspace_evidence
        if root != Path(goal.spec.workspace_root).resolve() or namespace != str(goal.generation):
            return "Run verification for this task and workspace before completing."
        if check_workspace:
            from tools.verification.verification_cache import fingerprint
            if fingerprint(root, bounded=False, exclude=exclude) != expected:
                ledger._mark_dirty()
                return ("Workspace inputs changed or could not be checked after verification. "
                        "Run tests again before completing.")
    if check_build and requires_project_build(goal.spec) and not has_current_project_build(goal, ledger):
        return "Run run_project_command(operation='build') for the current verified workspace before completing."
    if rejection := runtime_rejection(goal, ledger, check_workspace=check_workspace):
        return rejection
    if public_reproduction_profile(goal.spec):
        if rejection := reproduction_rejection(goal, ledger):
            return rejection
    if getattr(goal.spec, "requirement_checks", ()):
        from agent.verification.requirement_evidence import requirement_rejection
        if rejection := requirement_rejection(goal, ledger):
            return rejection
    if requires_paired_tests(goal.spec):
        return paired_test_rejection(goal, ledger, goal.progress.receipts.get("0", {}).get("artifacts"))
    return None


def can_auto_complete(goal: Any, ledger: Any) -> bool:
    """Finish a test contract once only its final verification can remain."""
    if (goal is None or not goal.active
            or getattr(goal.spec, "acceptance", None) not in ("tests", "script_runtime")):
        return False
    # The authoritative gate rechecks the workspace once, inside goal_complete.
    return completion_rejection(goal, ledger, check_workspace=False) is None
