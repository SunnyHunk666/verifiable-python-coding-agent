"""Find original repository test submissions that actually passed on both versions."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path

from evals.dev_acceptance.grader import _passed
from evals.dev_acceptance.run import ROOT, save


def read(path):
    return json.loads(path.read_bytes())


def all_green_nodes(trial, changed):
    items = trial.get("items", [])
    if (trial.get("exit_code") != 0 or trial.get("infrastructure_errors") is not False
            or trial.get("collection_errors") or not items or not all(map(_passed, items))
            or {i["file"] for i in items} != set(changed)):
        return set()
    return {(i["file"], i["nodeid"]) for i in items}


def classify(row, directory):
    grade = row["grade"]
    if grade.get("reason") == "no changed files":
        return "no_changed_files", None
    trials = grade.get("trials", {})
    buggy, fixed = trials.get("buggy", {}), trials.get("fixed", {})
    if not buggy or not fixed:
        return "missing_paired_trial", None
    if buggy.get("infrastructure_errors") or fixed.get("infrastructure_errors"):
        return "infrastructure_error", None
    if grade.get("passed") and (buggy.get("exit_code"), fixed.get("exit_code")) == (1, 0):
        return "passed_independent_grade", None
    if buggy.get("exit_code") == fixed.get("exit_code") == 1:
        return "both_suites_failed", None
    changed = grade.get("changed", [])
    nodes = all_green_nodes(buggy, changed)
    if not nodes or nodes != all_green_nodes(fixed, changed):
        return "other_or_incomplete_evidence", None
    receipts = read(directory / "agent.json").get("completion", {}).get("artifacts", {})
    receipts = {k.replace("\\", "/"): v for k, v in receipts.items()}
    digests = {}
    for name in changed:
        roots = [directory / "agent_workspace", *(directory / "grading" / v / "workspace" for v in ("buggy", "fixed"))]
        copies = [r / name for r in roots]
        if not all(p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest() == receipts.get(name) for p in copies):
            return "unconfirmed_artifact", None
        digests[name] = receipts[name]
    return "ineffective_all_green", {"files_sha256": digests, "nodes": sorted(n for _, n in nodes)}


def audit(root):
    attempts, public_runs, seeds = {}, set(), defaultdict(list)
    outcomes, by_issue = defaultdict(Counter), defaultdict(Counter)
    batches = {}
    separate = {}
    for folder, dirs, files in os.walk(root):
        dirs.sort()
        dirs[:] = [n for n in dirs if n not in {".git", ".venv", "__pycache__", "workspace", "agent_workspace",
                                                "grader", "grading", "memory", "repos", ".pytest_cache"}]
        path = Path(folder)
        if "public.json" in files and ("agent.json" in files or "agent.log" in files):
            public = read(path / "public.json")
            if isinstance(public, dict) and public.get("repository_workflow", {}).get("kind") == "test_generation":
                public_runs.add(path)
        if "results.json" not in files:
            continue
        report = read(path / "results.json")
        if not isinstance(report, dict):
            continue
        if report.get("mode") == "live":
            rows = report["tasks"]
        elif "setup" in report and "calibration" in report and "rows" in report:
            rows = report["rows"]
        else:
            if report.get("mode") == "offline_fixed_model_response":
                for child in path.iterdir():
                    if child.is_dir():
                        separate[child] = "offline_model_response_replay"
            for trial in report.get("trials", []):
                if isinstance(trial, dict) and trial.get("trial") and trial.get("seed"):
                    separate[path / trial["trial"]] = "seeded_repair"
            continue
        for row in rows:
            if row.get("workflow") != "test_generation":
                continue
            issue = row["id"]
            directory = path / row.get("directory", issue)
            if directory in attempts:
                raise ValueError(f"Duplicate attempt: {directory}")
            category, seed = classify(row, directory)
            outcome = row["agent"].get("outcome")
            outcomes[category][outcome] += 1
            by_issue[issue][category] += 1
            relative = directory.relative_to(root).as_posix()
            attempts[directory] = {"directory": relative, "issue": issue, "category": category, "workflow": outcome}
            batches[path] = batches.get(path, 0) + 1
            if seed:
                seeds[issue].append({"directory": relative, **seed})
    unindexed = public_runs - attempts.keys() - separate.keys()
    missing = attempts.keys() - public_runs
    return {"scope": "Original live repository test-generation attempts; one entry per run directory.",
            "batch_count": len(batches), "attempt_count": len(attempts), "issue_count": len(by_issue),
            "workflow_outcomes_by_category": outcomes, "by_issue": by_issue, "eligible_seeds_by_issue": seeds,
            "unindexed_public_runs": [p.relative_to(root).as_posix() for p in sorted(unindexed)],
            "missing_public_runs": [p.relative_to(root).as_posix() for p in sorted(missing)],
            "separately_accounted": {p.relative_to(root).as_posix(): separate[p] for p in sorted(public_runs & separate.keys())},
            "attempts": [attempts[p] for p in sorted(attempts)]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, default=ROOT / "evals/reports")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = audit(args.reports.resolve())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    save(args.output, result)
    print(json.dumps({k: result[k] for k in ("attempt_count", "issue_count", "eligible_seeds_by_issue",
                                             "unindexed_public_runs", "missing_public_runs")}, ensure_ascii=True))
