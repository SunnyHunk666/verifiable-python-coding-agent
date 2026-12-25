"""Replay the archived Requests #5087 edit and its model timeout, without a model API."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import time
from unittest.mock import patch

from agent.create_agent import ChatNode, _build_agent
from evals.dev_acceptance.repository_runtime import configure_repository_tools, public_validation_runner, repository_spec
from evals.dev_acceptance.run import RESULT_PUBLICATION_RESERVE_SECONDS, ROOT, save
from evals.local_bench.repo_pilot import BUILD_TASK, fresh_workspace, grade_changes, load_candidates, manifest
from tools.executor import ToolCall
from tools.workspace_policy import WorkspacePolicy


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def replay(output):
    archive = ROOT / "evals/reports/reserve_ab_live01"
    source = archive / BUILD_TASK / "r15"
    public = read(source / "public.json")
    repo = public["repository_workflow"]
    row = next(row for row in read(archive / "results.json")["tasks"]
               if row["directory"] == source.relative_to(archive).as_posix())
    events = [json.loads(line) for line in (source / "requests.jsonl").read_text().splitlines()]
    start = next(e for e in reversed(events) if e["event"] == "request_start")
    assert events[-1]["event"] == "budget_exhausted"
    hard_remaining = (row["worker_process"]["closeout_reserve_seconds"] + start["remaining_seconds"]
                      - (events[-1]["time_unix"] - start["time_unix"]))
    case = next(c for c in load_candidates(repos=["psf/requests"]) if c.instance_id == BUILD_TASK)
    output.mkdir(parents=True, exist_ok=False)
    ws = fresh_workspace(case, output / "workspace", source.parent / "grader")
    before = manifest(ws.repo_dir)
    policy = WorkspacePolicy.from_dict(public["file_policy"])
    spec = repository_spec(ws.repo_dir, public["goal"], policy, repo)
    with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(ws.repo_dir), OPENCLAW_NONINTERACTIVE="1"):
        runtime = _build_agent(ws.repo_dir, ws.repo_dir)
        runtime.goal.reset(public["goal"], spec)
        configure_repository_tools(runtime, spec, repo, output)
        ctx = runtime.context
        ctx["public_validation_paths"] = tuple(repo["public_tests"])
        ctx["public_validation_runner"] = public_validation_runner(ws.repo_dir, repo, output)
        edits = [tool for step in read(source / "trace.json") for tool in step["tool_calls"]
                 if tool["name"] in ("write", "edit") and not tool["is_error"]]
        for index, edit in enumerate(edits):
            args = json.loads(edit["arguments"])
            result = runtime.executor.execute(ToolCall(str(index), edit["name"], args))
            if result.is_error:
                raise ValueError(result.content)
        touched = "requests/models.py"
        archived_patch = (source / "agent_workspace" / touched).read_bytes()
        if (ws.repo_dir / touched).read_bytes() != archived_patch:
            raise ValueError("Replay did not produce the exact archived file")
        with patch("agent.runtime.chat_node.call_llm", side_effect=TimeoutError("replayed model timeout")) as model:
            started = time.monotonic()
            ctx["closeout_deadline"] = started + hard_remaining - RESULT_PUBLICATION_RESERVE_SECONDS
            try:
                ChatNode(ctx).exec(None)
            except TimeoutError:
                pass
            elapsed = time.monotonic() - started
            model.assert_called_once()
        ledger = ctx["verify_ledger"]
        done = runtime.goal.outcome == "done"
        report = {"source": source.relative_to(ROOT).as_posix(), "base_commit": case.base_commit,
                  "docker_image": repo["docker_image"], "live_model_requests": 0,
                  "historical_outcome": row["worker_process"]["reported_outcome"],
                  "hard_remaining_seconds_estimate": round(hard_remaining, 3),
                  "command_budget_seconds": round(hard_remaining - RESULT_PUBLICATION_RESERVE_SECONDS, 3),
                  "closeout_elapsed_seconds": round(elapsed, 3), "within_historical_window": elapsed <= hard_remaining,
                  "archived_file_sha256": hashlib.sha256(archived_patch).hexdigest(),
                  "workflow_done": done, "trigger": (runtime.goal.completion or {}).get("trigger"),
                  "verification": ledger.last_verification, "build_passed": bool(ledger.project_build_evidence),
                  "completed_steps": runtime.goal.progress.completed}
    grade = grade_changes(case, ws, before, policy, output / "grading", repo["python"], docker_image=repo["docker_image"])
    save(output / "grade.json", grade)
    report["independent_grade_passed"] = grade["passed"]
    save(output / "replay.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory for the replay")
    args = parser.parse_args()
    result = replay(args.output.resolve())
    print(json.dumps(result, ensure_ascii=True))
    raise SystemExit(0 if all(result[key] for key in ("workflow_done", "within_historical_window",
                                                      "independent_grade_passed")) else 1)
