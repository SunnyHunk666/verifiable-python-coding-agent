"""Replay calibrated public reproductions through the repository tools and goal completion."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from agent.create_agent import _build_agent
from evals.dev_acceptance.public_reproduction import DECORATOR_PROFILE
from evals.dev_acceptance import retention_fixture
from evals.dev_acceptance.repository_runtime import configure_repository_tools, public_validation_runner, repository_spec
from evals.dev_acceptance.run import save
from evals.local_bench.replay_implementation_evidence import ARCHIVE
from evals.local_bench.repo_pilot import fresh_workspace, grade_changes, load_candidates, manifest
from evals.local_bench.review_failed_regressions import read
from tools.executor import ToolCall
from tools.workspace_policy import WorkspacePolicy


def verify_retention_delivery(case, ws, baseline, policy, folder, repo, changes, run):
    public_file = retention_fixture.TEST.as_posix()
    digest = hashlib.sha256((ws.repo_dir / public_file).read_bytes()).hexdigest()
    if digest != baseline[public_file]:
        raise RuntimeError("The fixture copy changed the agent workspace")
    nodes = [item for command in run.metadata["verification"]["commands"]
             for item in command.get("pytest", {}).get("items", [])]
    if (sorted(item["nodeid"] for item in nodes) != sorted(repo["public_nodes"])
            or not all(item["phases"]["call"]["outcome"] == "passed" for item in nodes)):
        raise RuntimeError("The original public assertions did not both execute and pass")
    grade = grade_changes(case, ws, baseline, policy, folder, repo["python"], docker_image=repo["docker_image"])
    if set(grade["changed"]) != set(changes) or grade["scope_violations"]:
        raise RuntimeError(f"Unexpected submission diff: {grade['changed']}")
    result = grade["trials"]["submission"]
    if (result["timed_out"] or result["unmatched"] or result["exit_code"] not in (0, 1)
            or any(value not in ("PASSED", "FAILED") for group in ("target", "regression")
                   for value in result[group].values())):
        raise RuntimeError("Incomplete independent upstream grade")
    return {"workspace_test_sha256": digest, "grade": grade}


def replay_delivery_audit(output, calibration, issue_filter=None):
    """Pass the archived and reference files through normal tools in independent workspaces."""
    cases = {c.instance_id: c for c in load_candidates(repos=["pytest-dev/pytest"])}
    report = {"model_calls": 0, "cases": {}}
    output.mkdir(parents=True, exist_ok=True)
    calibrated = read(calibration)["cases"]
    selected = {issue_filter: calibrated[issue_filter]} if issue_filter else calibrated
    for issue, evidence in selected.items():
        if not evidence["qualified"]:
            continue
        case = cases[issue]
        archive = ARCHIVE / issue
        public = read(archive / "public.json")
        repo = {**public["repository_workflow"], "public_reproduction": evidence["profile"]}
        if (case.base_commit, repo["docker_image"]) != (evidence["base_commit"], evidence["image"]):
            raise ValueError("Calibration does not match repository inputs")
        decisions = report["cases"][issue] = {}
        versions = [("agent", "agent_workspace"), ("reference", "reference/workspace")]
        if issue == "pytest-dev__pytest-9279":
            versions.append(("reference_after_edit", "reference/workspace"))
        for side, source in versions:
            with tempfile.TemporaryDirectory(dir=output) as directory:
                temp = Path(directory)
                ws = fresh_workspace(case, temp / "workspace", archive / "grader")
                root = ws.repo_dir
                policy = WorkspacePolicy.from_dict(public["file_policy"])
                spec = repository_spec(root, public["goal"], policy, repo)
                baseline = manifest(root) if issue == retention_fixture.ISSUE else None
                with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(root), OPENCLAW_NONINTERACTIVE="1"):
                    rt = _build_agent(root, root)
                    rt.goal.reset(spec.objective, spec)
                    configure_repository_tools(rt, spec, repo, temp)
                    rt.context.update(public_validation_paths=tuple(repo["public_tests"]),
                                      public_validation_runner=public_validation_runner(root, repo, temp))

                    def call(name, **args):
                        result = rt.executor.execute(ToolCall("replay-" + name, name, args))
                        if result.is_error:
                            raise RuntimeError(result.content)
                        return result

                    version = evidence["versions"]["reference" if side == "reference_after_edit" else side]
                    changes = version["changed"]
                    for name, digest in changes.items():
                        data = (archive / source / name).read_bytes()
                        if hashlib.sha256(data).hexdigest() != digest:
                            raise ValueError(f"Archived artifact mismatch: {name}")
                        call("write", path=name, content=data.decode("utf-8"))
                    run = call("run_tests")
                    hint = run.metadata.get("next_tool_call")
                    if not run.metadata.get("test_ok"):
                        if baseline is not None:
                            raise RuntimeError(f"Calibrated public retention suite failed: {run.content}")
                        if hint or "public_reproduction" in run.metadata:
                            raise RuntimeError("A failed public suite unexpectedly issued a hint or reproduction evidence")
                        submitted = call("complete_task", step_id=0, artifacts=list(changes))
                        finish = call("goal_complete")
                        if submitted.metadata.get("step_receipt") or not rt.goal.active:
                            raise RuntimeError("Public test failure did not block closeout")
                        decisions[side] = {"verification": run.content, "stage": "public_suite_failed",
                                           "submitted": False, "completed": False, "finish": finish.content}
                        save(output / "runtime.json", report)
                        print(issue, side, "public_suite_failed", flush=True)
                        continue
                    receipt = run.metadata.get("public_reproduction", {})
                    expected = {r["status"] for r in version["runs"]}
                    if ({receipt.get("current", {}).get("status")} != expected
                            or receipt.get("base", {}).get("status") != "reported_bug"):
                        raise RuntimeError(f"Runtime differed from offline calibration: {run.content}")
                    accept = expected == {"expected_behavior"}
                    if not accept and (hint or receipt["verdict"] not in run.content):
                        raise RuntimeError("Failed reproduction must expose its verdict without a submission hint")
                    if accept:
                        if (not hint or hint["name"] != "complete_task" or hint["arguments"]["step_id"] != rt.goal.progress.index
                                or set(hint["arguments"]["artifacts"]) != set(changes)
                                or json.dumps(hint["arguments"]) not in run.content):
                            raise RuntimeError("Missing model-visible submission call for the current artifacts")
                        if side == "reference_after_edit":
                            path = root / next(iter(changes))
                            path.write_bytes(path.read_bytes() + b"\n# External edit after verification.\n")
                            stale = call(hint["name"], **hint["arguments"])
                            if (stale.metadata.get("step_receipt") or rt.goal.progress.index != 0 or not rt.goal.active
                                    or rt.context["verify_ledger"].workspace_evidence is not None):
                                raise RuntimeError("An old submission hint survived an external edit")
                            decisions[side] = {"old_hint": hint, "stale_submission": stale.content}
                            previous = receipt
                            run = call("run_tests")
                            hint = run.metadata["next_tool_call"]
                            receipt = run.metadata["public_reproduction"]
                            if (receipt["verdict"] != "resolved" or receipt["workspace"] == previous["workspace"]
                                    or run.metadata["reproduction_reused"]):
                                raise RuntimeError("Expected a new reproduction on the edited workspace")
                        decision = call(hint["name"], **hint["arguments"])
                    else:
                        decision = call("complete_task", step_id=0, artifacts=list(changes))
                    submitted = bool(decision.metadata.get("step_receipt"))
                    finish = call("goal_complete")
                    if submitted != accept or (rt.goal.outcome == "done") != accept or rt.goal.active == accept:
                        raise RuntimeError(f"Unexpected closeout: {finish.content}")
                    decisions.setdefault(side, {}).update({"verification": run.metadata["verification"], "receipt": receipt,
                                       "next_tool_call": hint, "feedback": run.content.splitlines()[:2],
                                       "submitted": submitted, "completed": rt.goal.outcome == "done",
                                       "finish": finish.content})
                    print(issue, side, receipt["verdict"], "completed", rt.goal.outcome == "done", flush=True)
                    if baseline is not None:
                        decisions[side].update(verify_retention_delivery(
                            case, ws, baseline, policy, temp / "grade", repo, changes, run))
                    if issue == retention_fixture.ISSUE and side == "agent":
                        # Isolate the default setting while preserving the historical implementation.
                        path = "src/_pytest/tmpdir.py"
                        source_text = (root / path).read_text(encoding="utf-8")
                        if source_text.count('default="all",') != 1:
                            raise ValueError("Ambiguous retention default in the historical submission")
                        call("write", path=path, content=source_text.replace('default="all",', 'default="failed",'))
                        if rt.context["verify_ledger"].public_reproduction is not None:
                            raise RuntimeError("Editing the default retained stale evidence")
                        rerun = call("run_tests")
                        fresh = rerun.metadata.get("public_reproduction", {})
                        if not rerun.metadata.get("test_ok") or fresh.get("verdict") != "resolved":
                            raise RuntimeError(rerun.content)
                        submitted = call("complete_task", step_id=0, artifacts=list(changes))
                        finish = call("goal_complete")
                        if not submitted.metadata.get("step_receipt") or rt.goal.outcome != "done":
                            raise RuntimeError(finish.content)
                        decisions["historical_with_corrected_default"] = {
                            "change": 'src/_pytest/tmpdir.py: default="all" -> default="failed"',
                            "receipt": fresh, "completed": True, "finish": finish.content,
                            "verification": rerun.metadata["verification"],
                            **verify_retention_delivery(case, ws, baseline, policy, temp / "corrected-grade",
                                                        repo, changes, rerun)}
                        print(issue, "historical_with_corrected_default", fresh["verdict"], flush=True)
                save(output / "runtime.json", report)


def replay(output):
    case = next(c for c in load_candidates(repos=["pytest-dev/pytest"]) if c.instance_id == "pytest-dev__pytest-7749")
    archive = ARCHIVE / case.instance_id
    public = read(archive / "public.json")
    repo = {**public["repository_workflow"], "public_reproduction": DECORATOR_PROFILE}
    output.mkdir(parents=True, exist_ok=True)
    report = {"issue": case.instance_id, "base_commit": case.base_commit, "model_calls": 0}
    with tempfile.TemporaryDirectory(dir=output) as directory:
        temp = Path(directory)
        root = fresh_workspace(case, temp / "workspace", archive / "grader").repo_dir
        spec = repository_spec(root, public["goal"], WorkspacePolicy.from_dict(public["file_policy"]), repo)
        with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(root), OPENCLAW_NONINTERACTIVE="1"):
            rt = _build_agent(root, root)
            rt.goal.reset(spec.objective, spec)
            configure_repository_tools(rt, spec, repo, temp)
            rt.context.update(public_validation_paths=tuple(repo["public_tests"]),
                              public_validation_runner=public_validation_runner(root, repo, temp))

            def call(name, **args):
                r = rt.executor.execute(ToolCall("replay-" + name, name, args))
                if r.is_error:
                    raise RuntimeError(r.content)
                return r

            bad, good = "src/_pytest/_code/source.py", "src/_pytest/assertion/rewrite.py"
            original = (root / bad).read_text(encoding="utf-8")
            draft = (archive / "agent_workspace" / bad).read_bytes()
            hashes = read(archive / "agent.json")["completion"]["artifacts"]
            if {k.replace("\\", "/"): v for k, v in hashes.items()} != {bad: hashlib.sha256(draft).hexdigest()}:
                raise ValueError("Historical submission digest mismatch")
            call("write", path=bad, content=draft.decode())
            for label, path, expected in (("historical", bad, "still_reproduces"), ("reference", good, "resolved")):
                if label == "reference":
                    call("write", path=bad, content=original)
                    call("write", path=good, content=(archive / "reference/workspace" / good).read_text(encoding="utf-8"))
                    if rt.context["verify_ledger"].public_reproduction is not None:
                        raise RuntimeError("Edit retained stale reproduction evidence")
                run = call("run_tests")
                receipt = run.metadata["public_reproduction"]
                if receipt["verdict"] != expected or not run.metadata["test_ok"]:
                    raise RuntimeError(run.content)
                decision = call("complete_task", step_id=0, artifacts=[path])
                if bool(decision.metadata.get("step_receipt")) != (expected == "resolved"):
                    raise RuntimeError(decision.content)
                report[label] = {"receipt": receipt, "suite": run.metadata["verification"], "submission": decision.content}
                print(label, expected, flush=True)
                if label == "historical":
                    rejection = call("goal_complete")
                    report[label]["finish"] = rejection.content
                    if not rt.goal.active or expected not in rejection.content:
                        raise RuntimeError("Failed reproduction did not block completion")
            if not call("run_tests").metadata.get("reproduction_reused"):
                raise RuntimeError("Could not reuse current reproduction")
            fixed = (root / good).read_bytes()
            (root / good).write_bytes(fixed + b"\n# external edit\n")
            report["stale_finish"] = call("goal_complete").content
            if not rt.goal.active or rt.goal.progress.index != 0:
                raise RuntimeError("External edit did not reopen the implementation step")
            call("write", path=good, content=fixed.decode())
            if call("run_tests").metadata["reproduction_reused"]:
                raise RuntimeError("Reused stale reproduction")
            call("complete_task", step_id=0, artifacts=[good])
            call("goal_complete")
            if rt.goal.outcome != "done" or rt.goal.completion["verification"]["public_reproduction"]["verdict"] != "resolved":
                raise RuntimeError("Fresh public reproduction did not authorize completion")
            report["completion"] = rt.goal.completion["text"]
    save(output / "runtime.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--delivery-calibration", type=Path)
    parser.add_argument("--issue", help="Select one issue from the supplied delivery calibration")
    args = parser.parse_args()
    if args.issue and not args.delivery_calibration:
        parser.error("--issue requires --delivery-calibration")
    if args.delivery_calibration:
        replay_delivery_audit(args.output.resolve(), args.delivery_calibration, args.issue)
    else:
        replay(args.output.resolve())
