"""Replay public tool feedback and independently grade five pytest #7490 submissions offline."""
import argparse
import hashlib
import os
from pathlib import Path
from unittest.mock import patch

from agent.create_agent import _build_agent
from evals.dev_acceptance.repository_runtime import configure_repository_tools, public_validation_runner, repository_spec
from evals.dev_acceptance.run import save
from evals.local_bench.repo_pilot import fresh_workspace, grade_changes, load_candidates, manifest
from evals.local_bench.review_failed_regressions import REPORTS, outcomes_only_7490, read, replace_once
from tools.executor import ToolCall
from tools.workspace_policy import WorkspacePolicy


ISSUE = "pytest-dev__pytest-7490"
CLI_GOAL = ("Write regression tests for the CLI output when a test adds an xfail marker dynamically. "
            "For -rX, assert the XPASS summary contains the test name and reason on the same line. "
            "For -rx, assert the XFAIL summary is followed by the reason on a later line.")


def replay(case, archive, name, source, objective, folder):
    public = read(archive / "public.json")
    repo = {**public["repository_workflow"], "observe_regression": True}
    policy = WorkspacePolicy.from_dict(public["file_policy"])
    ws = fresh_workspace(case, folder / "workspace", archive / "grader")
    before = manifest(ws.repo_dir)
    spec = repository_spec(ws.repo_dir, objective, policy, repo)
    with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(ws.repo_dir), OPENCLAW_NONINTERACTIVE="1"):
        runtime = _build_agent(ws.repo_dir, ws.repo_dir)
        runtime.goal.reset(objective, spec)
        configure_repository_tools(runtime, spec, repo, folder)
        runtime.context["public_validation_runner"] = public_validation_runner(ws.repo_dir, repo, folder)

        def call(tool, **kwargs):
            result = runtime.executor.execute(ToolCall(tool, tool, kwargs))
            if result.is_error:
                raise RuntimeError(result.content)
            return result

        written = call("write", path=name, content=source)
        tested = call("run_tests", paths=name)
        hints = tested.metadata.get("test_output_hints", [])
        if hints != written.metadata.get("test_output_hints", []):
            raise ValueError("Write and verification reported different hints")
        for hint in hints:
            location = f"{name}:{hint['line']} {hint['message']}"
            if not all(location in result.content for result in (written, tested)):
                raise ValueError("Tool feedback omitted the source location or explanation")
        call("complete_task", step_id=0, artifacts=[name])
        call("goal_complete")
        done = runtime.goal.outcome == "done"
    grade = grade_changes(case, ws, before, policy, folder / "grading", repo["python"],
                          docker_image=repo["docker_image"])
    return {"source_sha256": hashlib.sha256((ws.repo_dir / name).read_bytes()).hexdigest(),
            "docker_image": repo["docker_image"], "output_hints": hints, "workflow_done": done,
            "public_run": tested.metadata["buggy_regression"]["status"], "grade": grade["passed"],
            "differential": grade["differential"]["status"]}


def main(output):
    case = next(c for c in load_candidates(repos=["pytest-dev/pytest"]) if c.instance_id == ISSUE)
    controls = read(REPORTS / "regression_both_red_review/controls.json")["submissions"]
    rows = [r for r in controls if r["directory"].endswith("/" + ISSUE)]
    if len(rows) != 2:
        raise ValueError("Expected both archived submissions")
    output.mkdir(parents=True, exist_ok=False)
    report = {"issue": ISSUE, "base_commit": case.base_commit, "model_calls": 0, "cases": {}}
    for row in rows:
        archive = REPORTS / row["directory"]
        name = row["file"]
        data = (archive / "agent_workspace" / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError(f"Archive changed: {archive / name}")
        source = data.decode("utf-8").replace("\r\n", "\n")
        second = "v2/" in row["directory"]
        label = "second" if second else "first"
        objective = read(archive / "public.json")["goal"]
        expected = [(44, "separate_reason_line")] if second else [(45, "report_flag"), (104, "report_flag")]
        variants = [(label + "_original", source, objective, expected, False),
                    (label + "_corrected", outcomes_only_7490(source, second), objective, [], True)]
        if second:
            cli = replace_once(source, '"*XPASS*test_xpass_test*", "*xfail*"', '"*XPASS*test_xpass_test*xfail*"')
            variants.append(("cli_output_required", cli, CLI_GOAL, [], True))
            report["cli_control_goal"] = CLI_GOAL
        for variant, content, goal, locations, passed in variants:
            result = replay(case, archive, name, content, goal, output / variant)
            report["cases"][variant] = {"archive": row["directory"], **result}
            save(output / "replay.json", report)
            actual = [(h["line"], h["code"]) for h in result["output_hints"]]
            if (actual != locations or result["grade"] != passed or not result["workflow_done"]
                    or result["public_run"] != "call_failed"):
                raise RuntimeError(f"Unexpected {variant}: {result}")
            print(variant, actual, "paired grade:", passed, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    main(parser.parse_args().output.resolve())
