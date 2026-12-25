"""Run the two calibrated public bug fixes from untouched checkouts, three repeats per arm."""
import argparse
import difflib
import os
from pathlib import Path
import subprocess

from dotenv import load_dotenv

from core.llm_config import get_config
from evals.dev_acceptance.public_reproduction import observe
from evals.dev_acceptance.run import ROOT, save
from evals.local_bench.output_hint_ab import schedule
from evals.local_bench.replay_implementation_evidence import ARCHIVE
from evals.local_bench.repo_pilot import load_candidates, measure
from evals.local_bench.reproduction_review_ab import actions
from evals.local_bench.review_failed_regressions import REPORTS, read
from tools.git_boundary import clean_git_env


ISSUES = ("pallets__flask-4935", "pytest-dev__pytest-9064")


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], env=clean_git_env(), capture_output=True)


def trial(case, calibrated, folder, arm):
    archive = ARCHIVE / case.instance_id
    public = read(archive / "public.json")
    repo = public["repository_workflow"]
    policy = public["file_policy"]
    public_suite, = repo["public_tests"]
    tests, = policy["test_roots"]
    settings = (repo["kind"], policy["implementation"], tests, public_suite, repo["public_nodes"])
    if (not calibrated["qualified"] or calibrated["base_commit"] != case.base_commit
            or calibrated["image"] != repo["docker_image"]):
        raise ValueError("Public calibration does not match the selected checkout or image")
    profile = calibrated["profile"]
    m = measure(case, folder, 600, task=settings, max_steps=48, docker_image=repo["docker_image"],
                grader_dir=archive / "grader", public_reproduction=profile if arm == "B" else None)
    workspace = folder / "agent_workspace"
    grade = m["grade"]
    save(folder / "grade.json", grade)
    fresh = observe(workspace, repo, profile, None)
    save(folder / "public_check.json", fresh)
    agent = m["agent"]
    requests = agent["requests"] or {}
    grade_run = grade.get("trials", {}).get("submission", {})
    public_input = read(folder / "public.json")
    public_input.pop("workspace")
    actual = public_input["repository_workflow"].pop("public_reproduction", None)
    if actual != (profile if arm == "B" else None):
        raise RuntimeError("Worker received an unexpected contract")
    tree_result = git(workspace, "rev-parse", "HEAD^{tree}")
    tree_result.check_returncode()
    patches = {}
    for name in grade.get("changed", []):
        if name in grade["scope_violations"]:
            continue
        prev = git(workspace, "show", "HEAD:" + name)
        src = prev.stdout.decode("utf-8") if prev.returncode == 0 else ""
        current = (workspace / name).read_text(encoding="utf-8")
        patches[name] = "\n".join(difflib.unified_diff(src.splitlines(), current.splitlines(),
                                                      fromfile="base/" + name, tofile="submitted/" + name, lineterm=""))
    result = {"trial": folder.name, "issue": case.instance_id, "arm": arm, "base_commit": case.base_commit,
              "base_tree": tree_result.stdout.decode().strip(), "outcome": agent.get("outcome"),
              "process": m["worker_process"], "worker_seconds": round(m["agent_wall_seconds"], 2),
              "model": agent.get("settings", {}).get("model"), "routes": requests.get("routes"),
              "requests": requests.get("started"), "successful_requests": requests.get("succeeded"),
              "tokens": agent.get("tokens"), "tokens_complete": agent.get("tokens_complete"),
              "tool_calls": agent.get("tool_calls"), "actions": actions(folder), "patches": patches,
              "public_status": fresh["status"], "upstream_passed": grade["passed"],
              "upstream_targets": grade_run.get("target", {}), "upstream_counts": grade_run.get("counts", {}),
              "grade_error": grade.get("measurement_error"), "scope_violations": grade.get("scope_violations", [])}
    return result, public_input


def main(output):
    load_dotenv(ROOT / ".env", override=False)
    os.environ["LLM_CONFIG_PATH"] = str(ROOT / "config.yaml")
    _, model = get_config(reload=True).resolve_tier("primary")
    if model != "gpt-6.2-sol":
        raise ValueError("Expected GPT-6.2 Sol for this comparison")
    cases = {c.instance_id: c for c in load_candidates(repos=["pallets/flask", "pytest-dev/pytest"])}
    calibration = read(REPORTS / "public_reproduction_calibration03/calibration.json")["cases"]
    output.mkdir(parents=True, exist_ok=False)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    report = {"source_commit": revision, "worker_timeout_seconds": 600, "max_steps_per_flow": 48, "trials": []}
    initial = {}
    for index, (repeat, second, enabled) in enumerate(schedule(), 1):
        issue = ISSUES[int(second)]
        folder = output / f"trial{index:02}"
        row, data = trial(cases[issue], calibration[issue], folder, "B" if enabled else "A")
        row["repeat"] = repeat
        signature = (row["base_tree"], data)
        if initial.setdefault(issue, signature) != signature:
            raise RuntimeError("Starting tree or normalized public input differed between trials")
        report["trials"].append(row)
        save(folder / "result.json", row)
        save(output / "results.json", report)
        print(row["trial"], issue, row["arm"], row["outcome"], row["public_status"], row["upstream_passed"], flush=True)
        if not row["successful_requests"] and row["outcome"] != "timeout":
            raise RuntimeError("No successful model response; inspect worker telemetry")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    main(parser.parse_args().output.resolve())
