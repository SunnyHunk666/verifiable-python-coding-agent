"""A six-task external-baseline pilot. All arms share the repository grader."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from .mini_swe_worker import PILOT_CASES, VERSION, load_mini
from .overall_dataset import repository_preflight
from .overall_real_expansion import expanded_repository_tasks
from .run import ROOT, save
from evals.experiment_metrics import distribution, fingerprint, run_manifest


ARMS = ("mini", "react", "full")
WORKER = "evals.dev_acceptance.mini_swe_worker"


def catalog():
    pool = {row["id"]: row for row in expanded_repository_tasks() if row["kind"] == "fix"}
    return [{**pool[id], "order": list(ARMS[i % 3:] + ARMS[:i % 3])} for i, id in enumerate(PILOT_CASES)]


def summary(output):
    arms = {}
    cases = {}
    for arm in ARMS:
        rows = []
        for id in PILOT_CASES:
            path = output / id / arm / "measurement.json"
            if not path.is_file():
                continue
            row = json.loads(path.read_text(encoding="utf-8"))
            rows.append(row)
            cases.setdefault(id, {})[arm] = {"status": row["status"], "passed": row.get("artifact_passed"),
                                             "done": row.get("workflow_done"), "outcome": row.get("agent", {}).get("outcome")}
        graded = [r for r in rows if r["status"] == "measured" and not r["grade"].get("measurement_error")]
        token_counts = []
        for row in graded:
            req = row["agent"].get("requests") or {}
            if req.get("started") and req.get("usage_complete"):
                token_counts.append(req["input_tokens"] + req["output_tokens"])
        outcomes = Counter(r.get("agent", {}).get("outcome", "not_started") for r in rows)
        arms[arm] = {"planned": len(PILOT_CASES), "records": len(rows), "graded": len(graded),
                     "passed": sum(r["artifact_passed"] for r in graded),
                     "done": sum(r["workflow_done"] for r in graded),
                     "false_done": sum(r["workflow_done"] and not r["artifact_passed"] for r in graded),
                     "passed_without_done": sum(r["artifact_passed"] and not r["workflow_done"] for r in graded),
                     "final_scope_violations": sum(bool(r["grade"].get("scope_violations")) for r in graded),
                     "outcomes": dict(outcomes),
                     "agent_wall_seconds": distribution([r["agent_wall_seconds"] for r in graded]),
                     "total_tokens": distribution(token_counts)}
    return {"arms": arms, "cases": cases,
            "complete_triplets": sum(all(case.get(a, {}).get("status") == "measured" for a in ARMS) for case in cases.values()),
            "planned_runs": len(PILOT_CASES) * len(ARMS)}


def run(output, rows, *, count, timeout, steps):
    from dotenv import load_dotenv
    from core.llm_config import get_config
    from evals.local_bench.data import load_candidates
    from evals.local_bench.repo_pilot import calibrated, measure
    from tools.execution.docker_runtime import require_local_docker
    from .repository_container import boundary_probe

    require_local_docker()
    load_mini()
    selected = rows[:count]
    preflight = repository_preflight(selected)
    if preflight["archive_verified"] != count or preflight["current_images_match"] != count:
        raise RuntimeError(f"Preflight blocked: archive {preflight['archive_verified']}/{count}, "
                           f"Docker images {preflight['current_images_match']}/{count}")
    load_dotenv(ROOT / ".env", override=False)
    os.environ["OPENCLAW_NO_MODEL_FALLBACK"] = "1"
    os.environ["OPENCLAW_AUTO_COMMIT"] = "0"
    provider, model = get_config(reload=True).resolve_tier("primary")
    if not provider.api_key or provider.kind != "openai-responses":
        raise RuntimeError("The mini pilot requires a configured primary Responses API model")
    config = {"mini_version": VERSION, "model": model, "reasoning_effort": provider.extra.get("reasoning_effort"),
              "endpoint_host": urlsplit(provider.base_url).hostname, "timeout_seconds": timeout,
              "internal_max_steps_per_flow": steps, "mini_model_step_limit": 8 * steps,
              "analysis": "pilot, workspace result and completion scored separately"}
    identity = run_manifest(ROOT, dataset=rows, configuration=config)
    lock = {**config, "dataset_sha256": identity["dataset_sha256"], "source_sha256": identity["source"]["sha256"],
            "flags": identity["flags"], "environment": identity["environment"]}
    output.mkdir(parents=True, exist_ok=True)
    lock_path = output / "experiment_lock.json"
    if lock_path.is_file():
        if json.loads(lock_path.read_text(encoding="utf-8")) != lock:
            raise ValueError("This output directory belongs to a different experiment configuration")
    else:
        if any(output.iterdir()):
            raise ValueError("Use an empty output directory for a new experiment")
        save(lock_path, lock)
        save(output / "run_manifest.json", {**identity, "catalog": rows})
    cases = {c.instance_id: c for c in load_candidates(max_patch_files=4, max_f2p=10, max_p2p=130)}
    for row in selected:
        id, qual = row["id"], row["qualification"]
        case_dir = output / id
        case_dir.mkdir(exist_ok=True)
        calibration_file = case_dir / "calibration.json"
        case = cases[id]
        image = qual["image_id"]
        if calibration_file.is_file():
            control = json.loads(calibration_file.read_text(encoding="utf-8"))
        else:
            if (case_dir / "calibration").exists() or (case_dir / "boundary").exists():
                raise RuntimeError(f"Incomplete calibration at {case_dir}; preserve it and use a fresh output directory")
            boundary_probe(case_dir / "boundary", image)
            control = calibrated(case, case_dir / "calibration", docker_image=image, timeout=120)
            save(calibration_file, control)
        eligible = control["eligible"] and all(control[k] == qual[k] for k in
                                                 ("base_commit", "reference_sha256", "upstream_tests_sha256"))
        for arm in row["order"]:
            folder = case_dir / arm
            result = folder / "measurement.json"
            if result.is_file():
                continue
            if fingerprint(ROOT)["sha256"] != lock["source_sha256"]:
                raise RuntimeError("Evaluation source changed during the pilot")
            folder.mkdir()
            if eligible:
                options = {"worker_module": WORKER} if arm == "mini" else {}
                record = measure(case, folder, timeout, task=qual["task"], grader_dir=case_dir / "calibration/grader",
                                 docker_image=image, max_steps=steps, acceptance_timeout=120, whole_agent_arm=arm,
                                 **options)
                status = "measured" if not record["grade"].get("measurement_error") else "measurement_error"
            else:
                record = {"reason": control["status"]}
                status = "calibration_ineligible"
            save(result, {**record, "status": status, "arm": arm, "instance_id": id})
            save(output / "summary.json", summary(output))
            print(f"{id} {arm}: {status} pass={record.get('artifact_passed')} "
                  f"outcome={record.get('agent', {}).get('outcome')}", flush=True)
            if eligible and record["agent"].get("outcome") in ("worker_error", "environment_blocked"):
                raise RuntimeError(f"Pilot stopped at a worker error. See {folder}")
    return summary(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("list", "preflight", "run", "summary"):
        modes.add_argument(f"--{mode}", action="store_true")
    parser.add_argument("--output", type=Path, default=ROOT / "evals/reports/mini_swe_comparison01")
    parser.add_argument("--count", type=int, default=len(PILOT_CASES), choices=range(1, len(PILOT_CASES)+1))
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--max-steps", type=int, default=100)
    args = parser.parse_args()
    if args.timeout < 60 or args.max_steps < 2:
        parser.error("Use timeout >= 60 and max-steps >= 2")
    rows = catalog()
    if args.list:
        result = [{"id": r["id"], "order": r["order"], "image": r["qualification"]["image"]} for r in rows[:args.count]]
    elif args.preflight:
        result = repository_preflight(rows[:args.count])
    elif args.summary:
        result = summary(args.output.resolve())
    else:
        result = run(args.output.resolve(), rows, count=args.count, timeout=args.timeout, steps=args.max_steps)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
