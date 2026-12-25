"""Calibrate and compare repository workflows in consecutive, counterbalanced pairs."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from statistics import median

from evals.dev_acceptance.agent_source import git_source_state
from evals.dev_acceptance.run import ROOT, load_dict, save

from .data import load_candidates
from .repo_pilot import HOLDOUT, TASKS, calibrated, measure


def schedule(tasks, repeats):
    ids = list(tasks)
    if not ids:
        raise ValueError("experiment suite is empty")
    positions = {task: index for index, task in enumerate(ids)}
    for repeat in range(1, repeats + 1):
        offset = (repeat - 1) % len(ids)
        for task in ids[offset:] + ids[:offset]:
            order = ("baseline", "candidate") if (repeat + positions[task]) % 2 else ("candidate", "baseline")
            yield {"id": task, "repeat": repeat, "order": list(order)}


def summarize_state(rows, pairs, tasks):
    results = {(r["id"], r["repeat"], r["variant"]): r for r in rows}
    groups = {"all": []}
    excluded = {"pending": 0, "unusable": 0, "execution_mismatch": 0}
    for workflow, *_ in tasks.values():
        groups.setdefault(workflow, [])
    for pair in pairs:
        task, repeat = pair["id"], pair["repeat"]
        baseline = results.get((task, repeat, "baseline"))
        candidate = results.get((task, repeat, "candidate"))
        if baseline is None or candidate is None:
            excluded["pending"] += 1
            continue
        if not all(usable(row) for row in (baseline, candidate)):
            excluded["unusable"] += 1
            continue
        if execution_identity(baseline) != execution_identity(candidate):
            excluded["execution_mismatch"] += 1
            continue
        groups["all"].append((baseline, candidate))
        groups[tasks[task][0]].append((baseline, candidate))
    return {"excluded_pairs": excluded, **{name: summarize_group(group) for name, group in groups.items()}}


def execution_identity(row):
    settings = row["agent"]["settings"]
    return (settings.get("model"), settings.get("provider_kind"), settings.get("contract_version"),
            row["agent"]["requests"].get("routes"), settings.get("public_reproduction"))


def usable(row):
    return ("measurement_error" not in row["grade"]
            and bool(row["agent"].get("settings"))
            and (row["agent"].get("requests") or {}).get("started", 0) > 0
            and row["agent"]["outcome"] != "worker_error")


def _paired_counts(values):
    return {"baseline_pass": sum(a for a, _ in values), "candidate_pass": sum(b for _, b in values),
            "candidate_only": sum(b and not a for a, b in values), "baseline_only": sum(a and not b for a, b in values)}


def summarize_group(pairs):
    summary = {"pairs": len(pairs), "unique_tasks": len({pair[0]["id"] for pair in pairs})}
    for field in ("artifact_passed", "workflow_done"):
        summary[field] = _paired_counts([(a[field], b[field]) for a, b in pairs])
    grades = [(a.get("grade", {}), b.get("grade", {})) for a, b in pairs]
    observed = [(a.get("has_distinguishing_test"), b.get("has_distinguishing_test"))
                for a, b in grades if "has_distinguishing_test" in a or "has_distinguishing_test" in b]
    if observed:
        comparable = [(a, b) for a, b in observed if a is not None and b is not None]
        summary["has_distinguishing_test"] = {
            "comparable_pairs": len(comparable), "unknown_pairs": len(observed) - len(comparable),
            **_paired_counts(comparable),
        }
    for index, variant in enumerate(("baseline", "candidate")):
        agents = [pair[index]["agent"] for pair in pairs]
        stats = {"timeouts": sum(a["outcome"] == "timeout" for a in agents),
                 "agent_errors": sum(a["outcome"] == "error" for a in agents)}
        for event in ("first_write", "first_verification"):
            seconds = [a[event]["seconds"] for a in agents if a.get(event)]
            stats[event] = {"observed": len(seconds), "median_seconds": median(seconds) if seconds else None}
        for event in ("tool_errors", "scope_rejections"):
            counts = [a[event] for a in agents if a.get(event) is not None]
            stats[event] = {"observed": len(counts), "total": sum(counts)}
        seconds = [a["requests"]["completed_request_seconds"] for a in agents if a.get("requests")]
        stats["request_seconds"] = {"observed": len(seconds), "median": median(seconds) if seconds else None}
        summary[variant] = stats
    return summary


def revision_fingerprint():
    digest = hashlib.sha256()
    folders = ("agent", "core", "intent", "memory", "tools", "tools/builtins",
               "evals", "evals/dev_acceptance", "evals/local_bench")
    files = [ROOT / "config.yaml", HOLDOUT]
    files.extend(p for folder in folders for p in (ROOT / folder).glob("*.py") if not p.name.startswith("test_"))
    for path in sorted(files):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    for name in ("OPENCLAW_TOOL_PROFILE", "OPENCLAW_CODING_WORKFLOW", "OPENCLAW_LLM_MODEL"):
        digest.update(json.dumps([name, os.environ.get(name)]).encode())
    return digest.hexdigest()


def next_attempt(root):
    for index in range(1, 1000):
        path = root / f"attempt_{index:02d}"
        try:
            path.mkdir(parents=True)
        except FileExistsError:
            continue
        return path
    raise ValueError(f"too many attempts at {root}")


def run_experiment(out, setup, tasks, *, resume):
    report_path = out / "results.json"
    if resume:
        report = load_dict(report_path)
        if report.get("setup") != setup:
            raise ValueError("stored experiment setup or code differs from this invocation")
    else:
        report = {"setup": setup, "git": git_source_state(ROOT), "complete": False,
                  "calibration": {}, "rows": [], "summary": {}}
        save(report_path, report)
    pairs = setup["pairs"]
    cases = {case.instance_id: case for case in load_candidates() if case.instance_id in tasks}
    calibration = report["calibration"]
    for task in tasks:
        if calibration.get(task, {}).get("eligible"):
            continue
        folder = next_attempt(out / "calibration" / task)
        try:
            row = calibrated(cases[task], folder)
        except Exception as exc:
            row = {"id": task, "eligible": False, "error": str(exc)}
        calibration[task] = {**row, "directory": folder.relative_to(out).as_posix()}
        save(report_path, report)
        print(json.dumps({"id": task, "eligible": row["eligible"], "error": row.get("error")}), flush=True)
    if not all(row["eligible"] for row in calibration.values()):
        return 1

    rows = report["rows"]
    completed = {(r["id"], r["repeat"], r["variant"]) for r in rows}
    for pair in pairs if setup["live"] else ():
        task, repeat = pair["id"], pair["repeat"]
        grader = out / calibration[task]["directory"] / "grader"
        for variant in pair["order"]:
            if (task, repeat, variant) in completed:
                continue
            folder = next_attempt(out / f"repeat_{repeat:02d}" / task / variant)
            print(json.dumps({"id": task, "repeat": repeat, "starting": variant}), flush=True)
            row = measure(cases[task], folder, setup["timeout"], task=tasks[task],
                          variant=variant, grader_dir=grader)
            if not row["agent"].get("settings") and row["agent"]["outcome"] == "blocked":
                raise ValueError(row["agent"].get("reason", "model unavailable"))
            rows.append({"id": task, "repeat": repeat, "variant": variant,
                         "directory": folder.relative_to(out).as_posix(), **row})
            report["summary"] = summarize_state(rows, pairs, tasks)
            save(report_path, report)
            print(json.dumps({"id": task, "repeat": repeat, "variant": variant,
                              "outcome": row["agent"]["outcome"],
                              "artifact_passed": row["artifact_passed"]}), flush=True)
    report["complete"] = True
    report["summary"] = summarize_state(rows, pairs, tasks)
    save(report_path, report)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("regression", "holdout"), default="regression")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--repeat", type=int)
    args = parser.parse_args()
    repeats = args.repeat if args.repeat is not None else (3 if args.suite == "regression" else 1)
    if not 30 <= args.timeout <= 3600 or not 1 <= repeats <= 20:
        parser.error("timeout must be 30..3600 seconds, repeat must be 1..20")
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        parser.error("start without Git workspace overrides")
    tasks = TASKS if args.suite == "regression" else json.loads(HOLDOUT.read_text(encoding="utf-8"))
    setup = {"suite": args.suite, "timeout": args.timeout, "repeats": repeats, "live": args.run,
             "revision_fingerprint": revision_fingerprint(), "pairs": list(schedule(tasks, repeats))}
    out = args.output.resolve()
    if not args.resume:
        out.mkdir(parents=True)
    try:
        status = run_experiment(out, setup, tasks, resume=args.resume)
    except ValueError as exc:
        parser.error(str(exc))
    raise SystemExit(status)


if __name__ == "__main__":
    main()
