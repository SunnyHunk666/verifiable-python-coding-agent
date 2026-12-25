"""Audit archived generated tests and run three independent repairs of pytest #7673."""
import argparse
from concurrent.futures import ProcessPoolExecutor
import difflib
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

from agent.create_agent import _build_agent
from core.request_budget import summarize_requests
from evals.dev_acceptance.repository_runtime import configure_repository_tools, public_validation_runner, repository_spec, seed_feedback
from evals.dev_acceptance.run import ROOT, run_worker, save
from evals.local_bench.repo_pilot import fresh_workspace, grade_changes, load_candidates, manifest
from tools.executor import ToolCall
from tools.workspace_policy import WorkspacePolicy


ARCHIVE = ROOT / "evals/reports/gpt62_sol_docker30_live01"
ISSUE = "pytest-dev__pytest-7673"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def inputs(case, row, folder):
    source = ARCHIVE / row["directory"]
    public = read(source / "public.json")
    repo = public["repository_workflow"] = {**public["repository_workflow"], "observe_regression": True}
    policy = WorkspacePolicy.from_dict(public["file_policy"])
    ws = fresh_workspace(case, folder / "workspace", source / "grader")
    public["workspace"] = str(ws.repo_dir)
    tests = {}
    artifacts = {Path(k).as_posix(): v for k, v in read(source / "agent.json")["completion"]["artifacts"].items()}
    for name in row["grade"]["changed"]:
        if not policy.allows_write(Path(name)):
            raise ValueError(f"Unexpected archived file: {name}")
        raw = (source / "agent_workspace" / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != artifacts[name]:
            raise ValueError(f"Archive digest mismatch: {name}")
        tests[name] = raw.decode("utf-8")
    return public, repo, policy, ws, tests, manifest(ws.repo_dir)


def grade(case, ws, before, policy, folder, repo):
    result = grade_changes(case, ws, before, policy, folder / "grading", repo["python"], docker_image=repo["docker_image"])
    save(folder / "grade.json", result)
    return {k: v for k, v in result.items() if k != "trials"}


def offline(job):
    case, row, folder = job
    public, repo, policy, ws, tests, before = inputs(case, row, folder)
    spec = repository_spec(ws.repo_dir, public["goal"], policy, repo)
    with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(ws.repo_dir), OPENCLAW_NONINTERACTIVE="1"):
        runtime = _build_agent(ws.repo_dir, ws.repo_dir)
        runtime.goal.reset(public["goal"], spec)
        configure_repository_tools(runtime, spec, repo, folder)
        runtime.context["public_validation_runner"] = public_validation_runner(ws.repo_dir, repo, folder)
        feedback = seed_feedback(runtime, tests)
        runtime.executor.execute(ToolCall("end", "goal_complete", {}))
        done = runtime.goal.outcome == "done"
    if any((ws.repo_dir / name).read_bytes() != content.encode() for name, content in tests.items()):
        raise ValueError("Test files differ from archived submission")
    result = {"id": row["id"], "historical_pass": row["grade"]["passed"], "workflow_done": done,
              "feedback": feedback, "grade": grade(case, ws, before, policy, folder, repo)}
    save(folder / "result.json", result)
    print(case.instance_id, done, result["grade"]["passed"], flush=True)
    return result


def live(job):
    case, row, folder = job
    public, repo, policy, ws, tests, before = inputs(case, row, folder)
    public["regression_repair_seed"] = tests
    save(folder / "public.json", public)
    agent, process, wall = run_worker(folder / "public.json", folder / "agent.json",
                                      row["worker_process"]["timeout_seconds"])
    evaluation = grade(case, ws, before, policy, folder, repo)
    changes = {}
    for name in set(evaluation.get("changed", [])) | tests.keys():
        final = ws.repo_dir / name
        content = final.read_text(encoding="utf-8") if final.is_file() else ""
        changes[name] = "".join(difflib.unified_diff(tests.get(name, "").splitlines(True), content.splitlines(True),
                                                     fromfile="seed/" + name, tofile="final/" + name))
    result = {"trial": folder.name, "outcome": agent.get("outcome"), "model": agent.get("settings", {}).get("model"),
              "process": process, "wall_seconds": round(wall, 2), "grade": evaluation, "patch": changes,
              "requests": summarize_requests(folder / "requests.jsonl"),
              "tokens": agent.get("tokens"), "seed": read(folder / "seed.json") if (folder / "seed.json").exists() else None}
    save(folder / "result.json", result)
    return result


def main(stage, output):
    output.mkdir(parents=True, exist_ok=False)
    rows = [r for r in read(ARCHIVE / "results.json")["tasks"] if r["workflow"] == "test_generation"]
    cases = {c.instance_id: c for c in load_candidates(repos=["pytest-dev/pytest", "pallets/flask"])}
    if stage == "offline":
        jobs = [(cases[r["id"]], r, output / r["id"]) for r in rows if r["grade"].get("changed")]
        with ProcessPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(offline, jobs))
        report = {"excluded_no_submission": [r["id"] for r in rows if not r["grade"].get("changed")], "tasks": results}
    else:
        row = next(r for r in rows if r["id"] == ISSUE)
        results = []
        for i in range(1, 4):
            result = live((cases[ISSUE], row, output / f"trial{i}"))
            results.append(result)
            print(result["trial"], result["outcome"], result["grade"]["passed"], flush=True)
        report = {"case": ISSUE, "trials": results}
    save(output / "results.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("offline", "live"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    main(args.stage, args.output.resolve())
