"""Interpret public test executions on the original and submitted implementations."""
from tools.verification.regression_evidence import buggy_observation


def _test_results(trial, files):
    items = trial.get("items", [])
    observation = buggy_observation(trial, files)
    nodes = {i["nodeid"]: i for i in items}
    if trial.get("timed_out"):
        status = "timeout"
    elif trial.get("collection_errors"):
        status = "collection_error"
    elif len(nodes) != len(items):
        status = "duplicate_nodes"
    elif observation["status"] in ("call_failed", "all_passed") and any(
        any(i["phases"].get(s) != {"outcome": "passed", "xfail": False} for s in ("setup", "teardown"))
        or i["phases"].get("call", {}).get("xfail")
        or i["phases"].get("call", {}).get("outcome") not in ("passed", "failed")
        for i in items
    ):
        status = "incomplete_test_body"
    else:
        status = observation["status"]
    return {"status": status, "exit_code": trial.get("exit_code"), "nodes": nodes,
            "collection_errors": trial.get("collection_errors", []),
            "failure_output": trial.get("output", "")[-1800:] if trial.get("exit_code") else ""}


def compare_trials(base, submitted, files):
    before, after = (_test_results(trial, files) for trial in (base, submitted))
    sides = (before["status"], after["status"])
    if any(s not in ("call_failed", "all_passed") for s in sides):
        verdict = "unusable_execution"
    elif {(n, i["file"]) for n, i in before["nodes"].items()} != {(n, i["file"]) for n, i in after["nodes"].items()}:
        verdict = "different_tests"
    else:
        verdict = {("call_failed", "all_passed"): "distinguishes_change",
                   ("all_passed", "all_passed"): "passes_both",
                   ("call_failed", "call_failed"): "both_failed",
                   ("all_passed", "call_failed"): "submission_regressed"}[sides]
    return {"verdict": verdict, "base": before, "submitted": after}


def record_paired_tests(result, goal, ledger, runner, deadline, force):
    from zipfile import BadZipFile
    from agent.contracts import paired_test_rejection
    from tools.builtins.tool_def import ToolOutput

    bound = ledger.workspace_evidence
    if not result.metadata.get("test_ok") or not bound:
        ledger.paired_tests = None
        return result
    revision, generation = ledger.revision, goal.generation
    reused = not force and paired_test_rejection(goal, ledger) is None
    if not reused:
        ledger.paired_tests = None
        try:
            pair = runner(bound[1], deadline) if runner else {"verdict": "runner_unavailable"}
        except (OSError, ValueError, BadZipFile) as exc:
            pair = {"verdict": "unusable_execution", "reason": str(exc)}
        if revision != ledger.revision or generation != goal.generation or bound != ledger.workspace_evidence:
            pair = {"verdict": "inputs_changed"}
        else:
            pair = {**pair, "workspace": bound[1], "generation": generation, "revision": revision}
            ledger.paired_tests = pair
    else:
        pair = ledger.paired_tests
    message = paired_test_rejection(goal, ledger) or "The new tests distinguish the original and submitted implementations."
    details = []
    for side in ("base", "submitted"):
        if side not in pair:
            continue
        trial = pair[side]
        details.append(f"{side}: {trial['status']}")
        for node, item in list(trial["nodes"].items())[:5]:
            locations = item.get("failure_locations", {})
            failed_at = ", ".join(f"{phase} {loc['file']}:{loc['line']}" for phase, loc in locations.items())
            details.append(f"  {node}" + (f" ({failed_at})" if failed_at else ""))
        if trial["failure_output"]:
            details.append(trial["failure_output"])
    if pair.get("reason"):
        details.append(pair["reason"])
    return ToolOutput("\n".join([message, *details, result]),
                      {**result.metadata, "paired_tests": pair, "paired_reused": reused})
