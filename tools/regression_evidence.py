"""Interpret observed pytest phases on a known buggy checkout and its paired fix."""
from pathlib import PurePosixPath


def buggy_observation(trial, files):
    if trial.get("collection_errors") or trial.get("exit_code") not in (0, 1):
        return {"status": "invalid_run"}
    expected = {PurePosixPath(p.replace("\\", "/")).as_posix() for p in files}
    executed = set()
    failed = {}
    skipped = False
    for item in trial.get("items", []):
        phases = item["phases"]
        if item["file"] not in expected:
            return {"status": "different_files"}
        if any(phases.get(p, {}).get("outcome") == "failed" for p in ("setup", "teardown")):
            return {"status": "fixture_error"}
        if not all(phases.get(p) == {"outcome": "passed", "xfail": False} for p in ("setup", "teardown")):
            skipped = True
            continue
        call = phases.get("call", {})
        if call.get("xfail") or call.get("outcome") not in ("failed", "passed"):
            skipped = True
            continue
        executed.add(item["file"])
        if call["outcome"] == "failed":
            kind = item.get("failure_kind")
            if kind not in ("assertion", "exception"):
                # For example, strict XPASS can report a failure for a body that succeeded.
                return {"status": "unclassified_failure"}
            failed[item["nodeid"]] = kind
    if trial.get("infrastructure_errors"):
        return {"status": "invalid_run"}
    missing = sorted(expected - executed)
    if not expected or missing:
        return {"status": "missing_test_body", "missing": missing}
    if trial["exit_code"] == 0 and not failed:
        return {"status": "no_failing_body" if skipped else "all_passed"}
    if trial["exit_code"] == 1 and failed:
        return {"status": "call_failed", "failures": failed}
    return {"status": "invalid_run"}


def paired_observation(buggy, fixed, files):
    result = buggy_observation(buggy, files)
    result.update(buggy_exit=buggy["exit_code"], fixed_exit=fixed["exit_code"])
    if result["status"] != "call_failed":
        return result
    fixed_nodes = {(i["file"], i["nodeid"]) for i in fixed["items"] if all(
        i["phases"].get(phase) == {"outcome": "passed", "xfail": False} for phase in ("setup", "call", "teardown"))}
    failed_nodes = {(i["file"], i["nodeid"]) for i in buggy["items"] if i["nodeid"] in result["failures"]}
    expected_files = {PurePosixPath(p.replace("\\", "/")).as_posix() for p in files}
    if (fixed.get("infrastructure_errors") or fixed["exit_code"] != 0 or len(fixed_nodes) != len(fixed["items"])
            or {file for file, _ in fixed_nodes} != expected_files or not failed_nodes.issubset(fixed_nodes)):
        return {**result, "status": "fixed_did_not_confirm"}
    status = "assertion_failed_then_passed" if "assertion" in result["failures"].values() else "exception_then_passed"
    return {**result, "status": status}


def observed_regression(receipt, files):
    if not receipt or receipt.get("inputs_stable") is not True or receipt.get("verify_scope") != "targeted":
        return {"status": "no_current_run"}
    commands = receipt.get("verification", {}).get("commands", [])
    observed = [cmd for cmd in commands if "pytest" in cmd]
    if len(observed) != 1 or any(cmd["status"] != "passed" for cmd in commands if "pytest" not in cmd):
        return {"status": "invalid_run"}
    cmd = observed[0]
    return buggy_observation({**cmd["pytest"], "exit_code": cmd["exit_code"]}, files)
