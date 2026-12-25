"""Exercise the test-generation contract and the paired grader on archived pytest #7673."""
import argparse
import os
from pathlib import Path
from unittest.mock import patch

from agent.create_agent import _build_agent
from evals.dev_acceptance.repository_runtime import configure_repository_tools, public_validation_runner, repository_spec
from evals.dev_acceptance.run import ROOT, save
from evals.local_bench.repo_pilot import fresh_workspace, grade_changes, load_candidates, manifest
from evals.local_bench.replay_test_evidence import read
from tools.executor import ToolCall
from tools.workspace_policy import WorkspacePolicy


FILE = "testing/logging/test_caplog_handler_level.py"
# Keep a reference to the very same handler across caplog's teardown.
CONTROL = '''def test_restore_after_repeated_changes(testdir):
    testdir.makepyfile("""
        import logging
        import pytest

        @pytest.fixture
        def check_after_teardown():
            state = {}
            yield state
            assert state["handler"].level == state["original"]

        def test_change_twice(check_after_teardown, caplog):
            check_after_teardown.update(handler=caplog.handler, original=caplog.handler.level)
            caplog.set_level(logging.INFO)
            caplog.set_level(logging.ERROR)
    """)
    testdir.runpytest().assert_outcomes(passed=1)
'''


def replay(output):
    name = "pytest-dev__pytest-7673"
    archive = ROOT / "evals/reports/gpt62_sol_docker30_live01" / name
    public = read(archive / "public.json")
    repo = {**public["repository_workflow"], "observe_regression": True}
    policy = WorkspacePolicy.from_dict(public["file_policy"])
    case = next(c for c in load_candidates(repos=["pytest-dev/pytest"]) if c.instance_id == name)
    output.mkdir(parents=True, exist_ok=False)
    report = {"case": name, "base_commit": case.base_commit, "image": repo["docker_image"], "model_calls": 0}
    for label, content in (("archived", (archive / "agent_workspace" / FILE).read_text(encoding="utf-8")),
                           ("positive_control", CONTROL)):
        folder = output / label
        ws = fresh_workspace(case, folder / "workspace", archive / "grader")
        before = manifest(ws.repo_dir)
        spec = repository_spec(ws.repo_dir, public["goal"], policy, repo)
        with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(ws.repo_dir), OPENCLAW_NONINTERACTIVE="1"):
            runtime = _build_agent(ws.repo_dir, ws.repo_dir)
            runtime.goal.reset(public["goal"], spec)
            configure_repository_tools(runtime, spec, repo, folder)
            runtime.context["public_validation_runner"] = public_validation_runner(ws.repo_dir, repo, folder)

            def call(tool, **arguments):
                result = runtime.executor.execute(ToolCall(tool, tool, arguments))
                if result.is_error:
                    raise RuntimeError(result.content)
                return result

            call("write", path=FILE, content=content)
            execution = call("run_tests", paths=FILE)
            submission = call("complete_task", step_id=0, artifacts=[FILE])
            call("goal_complete")
            done = runtime.goal.outcome == "done"
        grade = grade_changes(case, ws, before, policy, folder / "grading", repo["python"],
                              docker_image=repo["docker_image"])
        report[label] = {"done": done, "step_result": submission.content,
                         "commands": execution.metadata["verification"]["commands"],
                         "completion": runtime.goal.completion and runtime.goal.completion["text"],
                         "grade": grade["passed"], "grading_rule": grade["grading_rule"],
                         "differential": grade["differential"]}
    save(output / "replay.json", report)
    for label, expected, status in (("archived", False, "all_passed"),
                                    ("positive_control", True, "assertion_failed_then_passed")):
        row = report[label]
        if row["done"] != expected or row["grade"] != expected or row["differential"]["status"] != status:
            raise RuntimeError(f"{label} did not reproduce the expected result. See {output / 'replay.json'}")
        print(label, row["done"], row["differential"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    replay(parser.parse_args().output.resolve())
