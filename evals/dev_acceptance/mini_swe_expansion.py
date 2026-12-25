"""Extend the frozen 90-task comparison with mini only, using archived controls."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashlib import sha256
import json
import os
from pathlib import Path
import random
from urllib.parse import urlsplit

from evals.experiment_metrics import fingerprint
from .mini_swe_comparison import ARMS, WORKER
from .mini_swe_worker import EXCLUDED_CASES, PILOT_CASES, QUALIFIED_COHORT, VERSION, load_mini
from .overall_dataset import repository_preflight
from .run import ROOT, save


REPORTS = ROOT / "evals/reports"
DEFAULT_OUTPUT = REPORTS / "mini_swe_expansion89"
ARCHIVE = REPORTS / "whole_agent_ab01"
PILOT = REPORTS / "mini_swe_comparison01"
SEED = 20261215
SMOKE = ("mwaskom__seaborn-3276", "pallets__flask-4160", "pytest-dev__pytest-11160")
WORKFLOWS = ("fix", "feature", "test_generation")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def public(path):
    return {k: v for k, v in read(path).items() if k not in ("workspace", "whole_agent_arm")}


def archive_case(id):
    return ARCHIVE / "repository_primary/r01" / id


def schedule(rows):
    kinds = {r["id"]: r["kind"] for r in rows}
    if tuple(kinds[id] for id in SMOKE) != WORKFLOWS:
        raise ValueError("Expected one initial case for each workflow")
    rng = random.Random(SEED)
    remaining = {}
    for kind in WORKFLOWS:
        ids = sorted(id for id, current in kinds.items() if current == kind and id not in (*SMOKE, *PILOT_CASES))
        rng.shuffle(ids)
        remaining[kind] = ids
    order = []
    while any(remaining.values()):
        for ids in remaining.values():
            if ids:
                order.append(ids.pop())
    return [list(SMOKE), *(order[i:i+10] for i in range(0, len(order), 10))]


def make_manifest():
    rows = read(QUALIFIED_COHORT)["repository_catalog"]
    if len(rows) != 90 or not set(EXCLUDED_CASES).issubset(r["id"] for r in rows):
        raise ValueError("Expected the frozen 90-task repository catalog")
    old = read(ARCHIVE / "experiment_lock.json")
    pilot = read(PILOT / "experiment_lock.json")
    config = old["configuration"]
    if (config["model"] != pilot["model"] or config["timeout_seconds"] != pilot["timeout_seconds"]
            or config["max_steps_per_flow"] != pilot["internal_max_steps_per_flow"]
            or old["endpoint_host"] != pilot["endpoint_host"] or old["flags"] != pilot["flags"]):
        raise ValueError("Archive and mini pilot settings differ")
    def runtime(files):
        return {k: v for k, v in files.items() if not k.startswith("evals/")}
    source = fingerprint(ROOT)
    for p in (ARCHIVE, PILOT):
        if runtime(read(p / "run_manifest.json")["source"]["files"]) != runtime(source["files"]):
            raise ValueError(f"Runtime source differs from {p.name}")
    catalog = []
    for row in rows:
        id = row["id"]
        if id in EXCLUDED_CASES:
            continue
        base = archive_case(id)
        q = row["qualification"]
        calibration = read(base / "calibration/calibration.json")
        private = base / "calibration/grader"
        if (not calibration["eligible"] or calibration["base_commit"] != q["base_commit"]
                or calibration["docker_image_id"] != q["image_id"]
                or digest(private / "upstream-tests.patch") != q["upstream_tests_sha256"]
                or digest(private / "reference.patch") != q["reference_sha256"]):
            raise ValueError(f"Archived calibration differs for {id}")
        expected = public(base / "full/public.json")
        if public(base / "react/public.json") != expected:
            raise ValueError(f"Archived public inputs differ for {id}")
        files = {}
        for arm in ARMS[1:]:
            path = base / arm / "measurement.json"
            if not usable(read(path)):
                raise ValueError(f"Archived {arm} measurement is incomplete for {id}")
            files[arm] = digest(path)
        if id in PILOT_CASES:
            trial = PILOT / id / "mini"
            if public(trial / "public.json") != expected or not usable(read(trial / "measurement.json")):
                raise ValueError(f"Mini pilot is incompatible for {id}")
            files["mini"] = digest(trial / "measurement.json")
        catalog.append({**row, "public_sha256": digest(base / "full/public.json"), "archived_measurements": files})
    return {"protocol": "mini-only-historical-pairing-v1", "source_sha256": source["sha256"],
            "original_cases": len(rows), "eligible_cases": len(catalog), "excluded": EXCLUDED_CASES,
            "new_runs": len(catalog)-len(PILOT_CASES), "reused_mini_runs": len(PILOT_CASES),
            "mini_version": VERSION, "seed": SEED, "baseline_round": 1,
            "configuration": {**config, "reasoning_effort": pilot["reasoning_effort"],
                              "endpoint_host": pilot["endpoint_host"], "flags": pilot["flags"]},
            "batches": schedule(catalog), "cases": catalog}


def usable(row):
    return row.get("status") == "measured" and not row.get("grade", {}).get("measurement_error")


def summarize(output, manifest):
    results = {}
    for row in manifest["cases"]:
        id = row["id"]
        trial = (PILOT / id / "mini/measurement.json" if id in PILOT_CASES else output / id / "measurement.json")
        if trial.is_file():
            mini = read(trial)
            results[id] = {"workflow": row["kind"], "status": mini["status"], "mini_reused": id in PILOT_CASES,
                           "arms": {"mini": mini, **{a: read(archive_case(id)/a/"measurement.json") for a in ARMS[1:]}}}
    groups = {}
    for name in ("all", *WORKFLOWS):
        planned = sum(name == "all" or r["kind"] == name for r in manifest["cases"])
        raw = [r for r in results.values() if name in ("all", r["workflow"])]
        comparable = [r["arms"] for r in raw if all(usable(a) for a in r["arms"].values())]
        arms = {}
        for arm in ARMS:
            rows = [r[arm] for r in comparable]
            arms[arm] = {"passed": sum(r["artifact_passed"] for r in rows),
                         "done": sum(r["workflow_done"] for r in rows),
                         "false_done": sum(r["workflow_done"] and not r["artifact_passed"] for r in rows),
                         "passed_without_done": sum(r["artifact_passed"] and not r["workflow_done"] for r in rows),
                         "scope_violations": sum(bool(r["grade"].get("scope_violations")) for r in rows),
                         "outcomes": dict(Counter(r["agent"]["outcome"] for r in rows))}
        groups[name] = {"planned": planned, "complete_triplets": len(comparable), "arms": arms,
                        "mini_measurement_status": dict(Counter(r["status"] for r in raw))}
    return {"original_cases": manifest["original_cases"], "excluded": manifest["excluded"],
            "new_mini_records": sum(not r["mini_reused"] for r in results.values()), "groups": groups,
            "cases": {id: {"status": row["status"], "workflow": row["workflow"], "mini_reused": row["mini_reused"],
                           "arms": {arm: {"passed": a.get("artifact_passed"), "done": a.get("workflow_done"),
                                           "outcome": a.get("agent", {}).get("outcome")} for arm, a in row["arms"].items()}}
                      for id, row in results.items()}}


def run(output, manifest, batches, workers):
    from dotenv import load_dotenv
    from core.llm_config import get_config
    from evals.local_bench.data import load_candidates
    from evals.local_bench.repo_pilot import measure
    from tools.execution.docker_runtime import require_local_docker

    require_local_docker()
    load_mini()
    load_dotenv(ROOT / ".env", override=False)
    settings = manifest["configuration"]
    for key, val in settings["flags"].items():
        if val is not None:
            os.environ[key] = val
    provider, model = get_config(reload=True).resolve_tier("primary")
    if (not provider.api_key or provider.kind != "openai-responses" or model != settings["model"]
            or provider.extra.get("reasoning_effort") != settings["reasoning_effort"]
            or urlsplit(provider.base_url).hostname != settings["endpoint_host"]
            or any(os.environ.get(k) != val for k, val in settings["flags"].items())):
        raise ValueError("Current inference settings differ from the archived experiment")
    by_id = {r["id"]: r for r in manifest["cases"]}
    local = {c.instance_id: c for c in load_candidates(max_patch_files=4, max_f2p=10, max_p2p=130)}

    def attempt(id):
        row = by_id[id]
        q = row["qualification"]
        baseline = archive_case(id)
        folder = output / id
        folder.mkdir()
        record = measure(local[id], folder, settings["timeout_seconds"], task=q["task"],
                         grader_dir=baseline / "calibration/grader", docker_image=q["image_id"],
                         acceptance_timeout=settings["calibration_timeout"], max_steps=settings["max_steps_per_flow"],
                         whole_agent_arm="mini", worker_module=WORKER,
                         expected_public=public(baseline / "full/public.json"))
        status = "measurement_error" if record["grade"].get("measurement_error") else "measured"
        save(folder / "measurement.json", {**record, "instance_id": id, "arm": "mini", "status": status})
        return record, status

    for batch in batches:
        remaining = [id for id in manifest["batches"][batch-1] if not (output / id / "measurement.json").is_file()]
        if not remaining:
            continue
        partial = [id for id in remaining if (output / id).exists()]
        if partial:
            raise RuntimeError(f"Preserved incomplete attempts: {partial}")
        check = repository_preflight([by_id[id] for id in remaining])
        save(output / f"preflight-{batch:02d}.json", check)
        if check["archive_verified"] != len(remaining) or check["current_images_match"] != len(remaining):
            raise RuntimeError(f"Batch {batch} local checkout or Docker identity check failed")
        if fingerprint(ROOT)["sha256"] != manifest["source_sha256"]:
            raise RuntimeError("Evaluation source changed during expansion")
        print(f"Batch {batch}: {len(remaining)} new mini attempts", flush=True)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(attempt, id): id for id in remaining}
            for future in as_completed(futures):
                result, status = future.result()
                outcome = result["agent"]["outcome"]
                print(f"{futures[future]}: {status} artifact={result['artifact_passed']} outcome={outcome}", flush=True)
                save(output / "summary.json", summarize(output, manifest))
                if status == "measurement_error" or outcome == "worker_error":
                    for pending in futures:
                        pending.cancel()
                    raise RuntimeError(f"Preserved diagnostic output for {futures[future]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ("prepare", "summary", "run"):
        mode.add_argument(f"--{name}", action="store_true")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--batch", type=int, action="append")
    parser.add_argument("--workers", type=int, choices=(1, 2, 3), default=1)
    args = parser.parse_args()
    output = args.output.resolve()
    manifest_file = output / "manifest.json"
    if args.summary:
        manifest = read(manifest_file)
    else:
        manifest = make_manifest()
        output.mkdir(parents=True, exist_ok=True)
        if manifest_file.exists() and read(manifest_file) != manifest:
            raise ValueError("Existing expansion manifest differs. Preserve it and use a new output directory.")
        if not manifest_file.is_file():
            save(manifest_file, manifest)
        if args.run:
            batches = args.batch or list(range(1, len(manifest["batches"])+1))
            if any(not 1 <= n <= len(manifest["batches"]) for n in batches):
                parser.error("Batch number is outside the frozen schedule")
            run(output, manifest, batches, args.workers)
    result = summarize(output, manifest)
    if not args.summary:
        save(output / "summary.json", result)
    print(json.dumps({k: v for k, v in result.items() if k != "cases"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
