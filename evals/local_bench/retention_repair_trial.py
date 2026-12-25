"""Run one live review of the archived #10442 feature draft, then grade the final checkout."""
import argparse
from hashlib import sha256
from pathlib import Path

from core.request_budget import summarize_requests
from evals.dev_acceptance.agent_source import git_source_state
from evals.dev_acceptance.delivery_examples import RETENTION
from evals.dev_acceptance.public_reproduction import observe
from evals.dev_acceptance.retention_fixture import ISSUE
from evals.dev_acceptance.run import ROOT, load_dict, run_worker, save
from evals.local_bench.regression_repair import grade, read
from evals.local_bench.replay_implementation_evidence import ARCHIVE
from evals.local_bench.repo_pilot import fresh_workspace, load_candidates, manifest
from evals.local_bench.reproduction_review_ab import actions, patch_from_seed
from tools.workspace_policy import WorkspacePolicy


def run(output, *, initial_diagnostics=None):
    case = next(c for c in load_candidates(repos=["pytest-dev/pytest"]) if c.instance_id == ISSUE)
    archive = ARCHIVE / ISSUE
    data = read(archive / "public.json")
    repo = data["repository_workflow"]
    repo.update(instance_id=ISSUE, public_reproduction=RETENTION)
    policy = WorkspacePolicy.from_dict(data["file_policy"])
    calibration = read(ROOT / "evals/reports/delivery_audit02/calibration.json")["cases"][ISSUE]
    if (not calibration["qualified"] or calibration["base_commit"] != case.base_commit
            or calibration["image"] != repo["docker_image"]):
        raise ValueError("Archive does not match the calibrated task")
    hashes = calibration["versions"]["agent"]["changed"]
    seed = {}
    for name, digest in hashes.items():
        if not policy.allows_write(Path(name)):
            raise ValueError(f"Unexpected draft path: {name}")
        raw = (archive / "agent_workspace" / name).read_bytes()
        if sha256(raw).hexdigest() != digest:
            raise ValueError(f"Archived draft changed: {name}")
        seed[name] = raw.decode("utf-8")
    source = git_source_state(ROOT)
    output.mkdir(parents=True, exist_ok=False)
    ws = fresh_workspace(case, output / "workspace", archive / "grader")
    before = manifest(ws.repo_dir)
    data.update(workspace=str(ws.repo_dir), reproduction_review_seed=seed)
    if initial_diagnostics is not None:
        data["initial_retention_diagnostics"] = initial_diagnostics
        repo["show_submission_hint"] = True
    save(output / "public.json", data)
    agent, process, seconds = run_worker(output / "public.json", output / "agent.json", 600)
    initial = load_dict(output / "seed.json")
    if (initial.get("files") != hashes or set(initial.get("pytest_nodes", {})) != set(repo["public_nodes"])
            or any(phases["call"]["outcome"] != "passed" for phases in initial["pytest_nodes"].values())
            or initial["public_reproduction"]["verdict"] != "explicit_policies_pass_default_retains_all"):
        raise RuntimeError("Initial observation missing or mismatched; inspect agent.log before retrying")
    requests = summarize_requests(output / "requests.jsonl") or {}
    final = observe(ws.repo_dir, repo, RETENTION, None)
    save(output / "public_check.json", final)
    evaluation = grade(case, ws, before, policy, output, repo)
    result = {"issue": ISSUE, "source": source, "base_commit": case.base_commit, "docker_image": repo["docker_image"],
              "seed_sha256": hashes, "seed_verdict": initial["public_reproduction"]["verdict"],
              "model": (agent.get("settings") or {}).get("model"), "routes": requests.get("routes", []),
              "requests": requests.get("started", 0), "successful_requests": requests.get("succeeded", 0),
              "tokens": agent.get("tokens"), "tokens_complete": agent.get("tokens_complete"),
              "worker_seconds": round(seconds, 2), "process": process, "outcome": agent.get("outcome"),
              "actions": actions(output), "patch_from_seed": patch_from_seed(ws, before, policy, evaluation, seed),
              "final_public_status": final["status"], "upstream_passed": evaluation["passed"],
              "upstream_counts": read(output / "grade.json").get("trials", {}).get("submission", {}).get("counts"),
              "scope_violations": evaluation["scope_violations"]}
    result["first_write"] = load_dict(output / "first_write.json")
    result["first_verification"] = load_dict(output / "first_verification.json")
    save(output / "result.json", result)
    print(ISSUE, result["outcome"], result["final_public_status"], result["upstream_counts"], flush=True)
    return result


def compare(output):
    output.mkdir(parents=True, exist_ok=False)
    rows = []
    baseline = None
    for index, details in enumerate((False, True, True, False), 1):
        folder = output / f"trial{index:02}"
        result = run(folder, initial_diagnostics=details)
        seed = read(folder / "seed.json")
        receipt = seed["public_reproduction"]
        signature = [result["source"], result["base_commit"], result["docker_image"], seed["files"],
                     seed["pytest_nodes"], seed["step"], receipt["verdict"], receipt["base"]["feedback"],
                     receipt["current"]["feedback"]]
        if baseline is None:
            baseline = signature
        if signature != baseline:
            raise RuntimeError("Initial evidence or source changed across trials")
        shown = read(folder / "initial_feedback.json")["run_tests"]
        if (shown == seed["run_tests"]) != details or ("explicit_policies_pass_default_retains_all" in shown) != details:
            raise RuntimeError("Initial feedback did not match the assigned condition")
        rows.append({"trial": folder.name, "arm": "B" if details else "A", **result})
        save(output / "results.json", {"issue": ISSUE, "order": "ABBA", "trials": rows})
        if not result["successful_requests"] or result["routes"] != [["openai", "gpt-6.2-sol"]]:
            raise RuntimeError("Model route or availability did not match the live comparison")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compare-initial-feedback", action="store_true", help="Run four matched trials in ABBA order")
    args = parser.parse_args()
    (compare if args.compare_initial_feedback else run)(args.output.resolve())
