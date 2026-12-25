"""Replay public examples on three revisions and join the archived hidden grade afterwards."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from evals.dev_acceptance.delivery_examples import BLACK, RETENTION
from evals.dev_acceptance.public_examples import STEPWISE
from evals.dev_acceptance.public_reproduction import observe
from evals.dev_acceptance.repository_container import command
from .data import load_candidates
from .fetch import _WORK, apply_patch
from .repo_pilot import fresh_workspace


PROBE = Path(__file__).with_name("public_issue_probe.py")
PROFILES = {"pytest-dev__pytest-9064": STEPWISE, "pytest-dev__pytest-9279": BLACK,
            "pytest-dev__pytest-8447": BLACK, "pytest-dev__pytest-10442": RETENTION}


def read(path):
    return json.loads(path.read_bytes())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def eligible(t):
    if t["workflow"] not in {"fix", "feature"} or not t["workflow_done"] or t["artifact_passed"]:
        return False
    trial = t["grade"]["trials"]["submission"]
    return "FAILED" in trial["target"].values() and set(trial["regression"].values()) == {"PASSED"}


def run_probe(root, repository, case_id, driver):
    if case_id in PROFILES:
        return observe(root, repository, PROFILES[case_id], None)
    argv = command(root, repository["docker_image"],
                   ["-c", driver, case_id], 75,
                   package_root=repository["package_root"])
    proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=85)
    for line in reversed(proc.stdout.splitlines()):
        if proc.returncode == 0 and line.startswith("PUBLIC_RESULT="):
            return json.loads(line.split("=", 1)[1])
    raise RuntimeError(f"{case_id}: container exit {proc.returncode}: {(proc.stdout + proc.stderr)[-700:]}")


def verdict(trials):
    base, submitted, reference = (trials[k]["status"] for k in ("base", "submission", "reference"))
    if base != "reported_bug":
        return "baseline_unconfirmed"
    if submitted == "explicit_policies_pass_default_retains_all":
        return "partial_public_behavior"
    if submitted == "reported_bug" and reference == "expected_behavior":
        return "public_bug_remains"
    if submitted == "expected_behavior" and reference == "expected_behavior":
        return "example_passes_hidden_fails"
    if submitted == "expected_behavior" and reference in {"reported_bug", "unexpected_behavior"}:
        return "example_passes_reference_differs"
    if submitted == "reported_bug" and reference == "reported_bug":
        return "both_retain_example_symptom"
    return "inspect_observations"


def probe_sources(case_id):
    if case_id not in PROFILES:
        return [PROBE]
    package = PROBE.parents[1] / "dev_acceptance"
    paths = [package / name for name in ("public_reproduction.py", "public_examples.py", "delivery_examples.py")]
    profile = PROFILES[case_id]
    if profile in {RETENTION, BLACK}:
        paths.append(package / "examples" / ("tmp_retention.py" if profile == RETENTION else "black_collection.py"))
    return paths


def review(archive, task, case):
    folder = archive / case.instance_id
    config = read(folder / "public.json")
    repository = config["repository_workflow"]
    calibration = read(folder / "calibration.json")
    private = folder / "grader"
    reference_hash = digest((private / "reference.patch").read_bytes())
    if (repository["instance_id"] != case.instance_id or not calibration["eligible"]
            or calibration["base_commit"] != case.base_commit
            or calibration["reference_sha256"] != reference_hash
            or calibration["docker_image_id"] != repository["docker_image"]
            or not repository["docker_image"].startswith("sha256:")):
        raise ValueError(f"Calibration mismatch for {case.instance_id}")
    artifacts = {p.replace("\\", "/"): h for p, h in task["agent"]["completion"]["artifacts"].items()}
    if set(artifacts) != set(task["grade"]["changed"]):
        raise ValueError(f"Incomplete submission manifest for {case.instance_id}")
    scratch = _WORK / "screen"
    scratch.mkdir(parents=True, exist_ok=True)
    sources = {p.name: p.read_bytes() for p in probe_sources(case.instance_id)}
    driver = sources.get(PROBE.name, b"").decode("utf-8")
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        ws = fresh_workspace(case, Path(tmp) / "w", private)
        base = run_probe(ws.repo_dir, repository, case.instance_id, driver)
        originals = {}
        created_dirs = set()
        for name, sha in artifacts.items():
            target = (ws.repo_dir / name).resolve()
            source = (folder / "agent_workspace" / name).resolve()
            if not target.is_relative_to(ws.repo_dir) or not source.is_relative_to(folder / "agent_workspace"):
                raise ValueError(f"Invalid artifact path: {name}")
            data = source.read_bytes()
            if digest(data) != sha:
                raise ValueError(f"Submission artifact changed: {name}")
            originals[target] = target.read_bytes() if target.exists() else None
            created_dirs.update(p for p in target.parents if not p.exists())
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        submission = run_probe(ws.repo_dir, repository, case.instance_id, driver)
        for path, data in originals.items():
            if data is None:
                path.unlink()
            else:
                path.write_bytes(data)
        for directory in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
            directory.rmdir()
        apply_patch(ws, "reference.patch")
        reference = run_probe(ws.repo_dir, repository, case.instance_id, driver)
    if any(p.read_bytes() != sources[p.name] for p in probe_sources(case.instance_id)):
        raise ValueError(f"Probe changed during replay: {case.instance_id}")
    trials = {"base": base, "submission": submission, "reference": reference}
    hidden = task["grade"]["trials"]["submission"]
    return {"id": case.instance_id, "verdict": verdict(trials), "trials": trials,
            "issue": config["goal"].split("\n\n", 1)[-1].splitlines()[0], "base_commit": case.base_commit,
            "image": repository["docker_image"], "reference_sha256": reference_hash,
            "probe_sha256": {name: digest(data) for name, data in sources.items()},
            "archive": archive.name, "public_config_sha256": digest((folder / "public.json").read_bytes()),
            "artifacts": artifacts, "historical_failed_targets": [k for k, v in hidden["target"].items() if v == "FAILED"],
            "historical_passed_regressions": len(hidden["regression"])}


def summarize(archive, output, tasks):
    rows = []
    for task in tasks:
        case_id = task["id"]
        row = read(output / (case_id + ".json"))
        expected_sources = {p.name: digest(p.read_bytes()) for p in probe_sources(case_id)}
        submission = task["grade"]["trials"]["submission"]
        artifacts = {p.replace("\\", "/"): h for p, h in task["agent"]["completion"]["artifacts"].items()}
        if (row["id"] != case_id or row["archive"] != archive.name or row["probe_sha256"] != expected_sources
                or row["public_config_sha256"] != digest((archive / case_id / "public.json").read_bytes())
                or row["artifacts"] != artifacts or row["historical_passed_regressions"] != len(submission["regression"])
                or set(row["historical_failed_targets"]) != {k for k, v in submission["target"].items() if v == "FAILED"}
                or row["verdict"] != verdict(row["trials"])):
            raise ValueError(f"Stale review: {case_id}")
        rows.append(row)
    counts = Counter(row["verdict"] for row in rows)
    lines = ["# 公开行为离线复核", "", f"源报告 {archive.name}，共 {len(rows)} 题。", ""]
    lines.extend(f"- {key}　{count}" for key, count in sorted(counts.items()))
    lines.extend(["", "| 逐题证据 | 旧版 | Agent 提交 | 参考版 | 隐藏目标失败数 |",
                  "|---|---|---|---|---:|"])
    for row in rows:
        case_id = row["id"]
        states = [row["trials"][k]["status"] for k in ("base", "submission", "reference")]
        cells = [f"[{case_id}]({case_id}.json)", *states, str(len(row["historical_failed_targets"]))]
        lines.append("| " + " | ".join(cells) + " |")
    (output / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--case", action="append")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--summarize-only", action="store_true", help="Verify and summarize previously recorded trials")
    args = parser.parse_args()
    archive = args.archive.resolve()
    tasks = [t for t in read(archive / "results.json")["tasks"] if eligible(t)]
    if not tasks:
        parser.error("Archive contains no eligible cases")
    if args.summarize_only:
        if args.case:
            parser.error("The summary covers the entire eligible cohort")
        summarize(archive, args.output, tasks)
        return
    if args.case:
        if set(args.case) - {t["id"] for t in tasks}:
            parser.error("Requested case outside eligible cohort")
        tasks = [t for t in tasks if t["id"] in args.case]
    cases = {c.instance_id: c for c in load_candidates(max_patch_files=4, max_f2p=10, max_p2p=130)}
    args.output.mkdir(parents=True, exist_ok=True)
    errors = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        jobs = {pool.submit(review, archive, t, cases[t["id"]]): t["id"] for t in tasks}
        for job in as_completed(jobs):
            name = jobs[job]
            try:
                row = job.result()
            except Exception as exc:
                errors.append(name)
                print(name, repr(exc), flush=True)
                continue
            path = args.output / (name + ".json")
            path.with_suffix(".tmp").write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
            path.with_suffix(".tmp").replace(path)
            print(name, row["verdict"], flush=True)
    if errors:
        raise SystemExit(f"Replay errors: {errors}")
    if not args.case:
        summarize(archive, args.output, tasks)


if __name__ == "__main__":
    main()
