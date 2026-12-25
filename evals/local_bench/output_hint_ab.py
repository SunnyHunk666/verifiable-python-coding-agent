"""Interleave twelve seeded reviews of pytest #7490 with and without public stdout hints."""
import argparse
import difflib
import hashlib
from pathlib import Path

from core.request_budget import summarize_requests
from evals.dev_acceptance.run import load_dict, run_worker, save
from evals.local_bench.regression_repair import grade
from evals.local_bench.replay_output_hints import ISSUE
from evals.local_bench.repo_pilot import fresh_workspace, load_candidates, manifest
from evals.local_bench.review_failed_regressions import REPORTS, read
from tools.workspace_policy import WorkspacePolicy


def schedule():
    # Every block contains both archives and both arms. Alternate which arm goes first for each archive.
    for repeat in range(3):
        for second, enabled in ((False, False), (False, True), (True, True), (True, False)):
            yield repeat + 1, second, enabled != bool(repeat % 2)


def trial(case, folder, row, enabled):
    archive = REPORTS / row["directory"]
    name = row["file"]
    raw = (archive / "agent_workspace" / name).read_bytes()
    if hashlib.sha256(raw).hexdigest() != row["sha256"]:
        raise ValueError("Archive digest mismatch")
    source = raw.decode("utf-8")
    public = read(archive / "public.json")
    repo = public["repository_workflow"] = {**public["repository_workflow"], "observe_regression": True}
    policy = WorkspacePolicy.from_dict(public["file_policy"])
    ws = fresh_workspace(case, folder / "workspace", archive / "grader")
    before = manifest(ws.repo_dir)
    public.update(workspace=str(ws.repo_dir), max_steps_per_flow=48,
                  regression_review_seed={name: source}, pytest_output_hints=enabled)
    save(folder / "public.json", public)
    agent, process, wall = run_worker(folder / "public.json", folder / "agent.json", 600)
    seed = load_dict(folder / "seed.json")
    requests = summarize_requests(folder / "requests.jsonl") or {}
    if not requests.get("succeeded") and agent.get("outcome") != "timeout":
        raise RuntimeError(f"No successful model response in {folder.name}. Inspect agent.log before continuing.")
    if (seed.get("observation", {}).get("status") != "call_failed"
            or bool(seed.get("output_hints")) != enabled
            or any(h["message"] not in seed["run_tests"] for h in seed["output_hints"])):
        raise RuntimeError("The first-turn public feedback did not match this arm.")
    evaluation = grade(case, ws, before, policy, folder, repo)
    changes = {}
    for path in sorted(set(evaluation.get("changed", [])) | {name}):
        final = ws.repo_dir / path
        after = final.read_text(encoding="utf-8") if final.is_file() else ""
        original = source if path == name else ""
        changes[path] = "".join(difflib.unified_diff(original.splitlines(True), after.splitlines(True),
                                                   fromfile="seed/" + path, tofile="final/" + path))
    settings = agent.get("settings") or load_dict(folder / "settings.json")
    return {"archive": row["directory"], "seed_sha256": row["sha256"], "hints": seed["output_hints"],
            "outcome": agent.get("outcome", "error"), "model": settings.get("model"), "process": process,
            "wall_seconds": round(wall, 2), "requests": requests.get("started"), "routes": requests.get("routes"),
            "tokens": agent.get("tokens"), "tool_calls": agent.get("tool_calls"),
            "grade": evaluation.get("passed"), "differential": evaluation.get("differential", {}).get("status"),
            "patch": changes}


def main(output):
    case = next(c for c in load_candidates(repos=["pytest-dev/pytest"]) if c.instance_id == ISSUE)
    controls = read(REPORTS / "regression_both_red_review/controls.json")["submissions"]
    rows = {r["directory"]: r for r in controls if r["directory"].endswith("/" + ISSUE)}
    output.mkdir(parents=True, exist_ok=False)
    report = {"issue": ISSUE, "base_commit": case.base_commit, "max_steps": 48, "timeout_seconds": 600, "trials": []}
    for i, (repeat, second, enabled) in enumerate(schedule(), 1):
        key = "repo_docker_closeout10_live600" + ("_v2" if second else "") + "/" + ISSUE
        folder = output / f"trial{i:02}"
        result = trial(case, folder, rows[key], enabled)
        result.update(trial=folder.name, repeat=repeat, seed="second" if second else "first", enabled=enabled)
        save(folder / "result.json", result)
        report["trials"].append(result)
        save(output / "results.json", report)
        print(folder.name, result["seed"], enabled, result["outcome"], result["grade"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    main(parser.parse_args().output.resolve())
