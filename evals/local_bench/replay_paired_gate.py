"""Drive explicit fix/feature plus tests contracts through the live executor with no model."""
import argparse
import hashlib
from itertools import count
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from agent.create_agent import _build_agent
from evals.dev_acceptance.repository_runtime import configure_repository_tools, public_validation_runner, repository_spec
from evals.dev_acceptance.run import save
from evals.local_bench.replay_implementation_evidence import ARCHIVE, CONTROLS, TEST
from evals.local_bench.repo_pilot import fresh_workspace, load_candidates
from evals.local_bench.review_failed_regressions import read
from tools.executor import ToolCall
from tools.workspace_policy import WorkspacePolicy


def exercise(case, folder):
    src = ARCHIVE / case.instance_id
    control = CONTROLS[case.instance_id]
    impl = control["implementation"]
    data = read(src / "public.json")
    repo = {**data["repository_workflow"], "require_regression_tests": True}
    policy = WorkspacePolicy.from_dict(data["file_policy"])
    root = fresh_workspace(case, folder / "workspace", src / "grader").repo_dir
    text = data["goal"] + "\nAlso deliver new tests that demonstrate the implementation change."
    spec = repository_spec(root, text, policy, repo)
    raw = (src / "agent_workspace" / impl).read_bytes()
    digests = {k.replace("\\", "/"): v for k, v in read(src / "agent.json")["completion"]["artifacts"].items()}
    if hashlib.sha256(raw).hexdigest() != digests[impl]:
        raise ValueError("Archived implementation has changed")
    report = {"plan": spec.plan.to_dict(), "base_commit": case.base_commit, "attempts": {}}
    with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(root), OPENCLAW_NONINTERACTIVE="1"):
        rt = _build_agent(root, root)
        rt.goal.reset(text, spec)
        configure_repository_tools(rt, spec, repo, folder)
        rt.context.update(public_validation_paths=tuple(repo["public_tests"]),
                          public_validation_runner=public_validation_runner(root, repo, folder))
        seq = count()

        def call(tool, **kwargs):
            result = rt.executor.execute(ToolCall(str(next(seq)), tool, kwargs))
            if result.is_error:
                raise RuntimeError(result.content)
            return result

        def submit(paths):
            return call("complete_task", step_id=0, artifacts=paths)

        # Exercise both authoring orders through the normal file tools.
        if repo["kind"] == "fix":
            call("write", path=TEST, content=control["weak"])
        call("write", path=impl, content=raw.decode("utf-8"))
        for kind, expected in (("weak", "passes_both"), ("error", "unusable_execution"),
                               ("strong", "distinguishes_change")):
            call("write", path=TEST, content=control[kind])
            if rt.context["verify_ledger"].paired_tests is not None:
                raise RuntimeError("A write left old paired evidence current")
            run = call("run_tests")
            pair = run.metadata.get("paired_tests", {})
            if not run.metadata.get("test_ok") or pair.get("verdict") != expected:
                raise RuntimeError(f"Unexpected {kind} verification: {run.content}")
            if kind == "strong":
                if not call("run_tests").metadata.get("paired_reused"):
                    raise RuntimeError("Identical successful evidence could not be reused")
                if submit([impl]).metadata.get("step_receipt"):
                    raise RuntimeError("An incomplete artifact list was accepted")
            decision = submit([impl, TEST])
            if bool(decision.metadata.get("step_receipt")) != (kind == "strong"):
                raise RuntimeError(decision.content)
            report["attempts"][kind] = {"pair": pair, "submission": decision.content, "public_suite": True}
            if kind != "strong":
                end = call("goal_complete")
                report["attempts"][kind]["finish_rejection"] = end.content
                if expected not in end.content or not rt.goal.active or rt.goal.progress.index != 0:
                    raise RuntimeError("Rejected tests did not leave the implementation open")
            print(case.instance_id, kind, expected, flush=True)
        # An external editor bypasses note_mutation. The finish gate must still reopen edits.
        path = root / TEST
        path.write_text(control["weak"], encoding="utf-8")
        stale = call("goal_complete")
        if not rt.goal.active or rt.goal.progress.index != 0:
            raise RuntimeError("External edit did not invalidate completion")
        report["external_edit_rejection"] = stale.content
        call("write", path=TEST, content=control["strong"])
        if call("run_tests").metadata.get("paired_reused") or not submit([TEST, impl]).metadata.get("step_receipt"):
            raise RuntimeError("Could not submit fresh evidence after correction")
        if repo.get("build_profile"):
            build = call("run_project_command", operation="build")
            if not build.metadata.get("build_ok"):
                raise RuntimeError(build.content)
        call("goal_complete")
        if rt.goal.outcome != "done":
            raise RuntimeError("Verified delivery could not finish")
        if rt.goal.completion["verification"]["test_files"][TEST]["status"] != "observed":
            raise RuntimeError("Completion omitted the execution of the new test")
        report["completion"] = rt.goal.completion["text"]
    return report


def replay(output):
    cases = {c.instance_id: c for c in load_candidates(repos=["psf/requests", "pallets/flask"])}
    output.mkdir(parents=True, exist_ok=True)
    report = {"model_calls": 0, "cases": {}}
    with tempfile.TemporaryDirectory(dir=output) as temp:
        for name in CONTROLS:
            report["cases"][name] = exercise(cases[name], Path(temp) / name)
    save(output / "runtime.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    replay(parser.parse_args().output.resolve())
