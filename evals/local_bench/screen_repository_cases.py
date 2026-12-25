"""Qualify repository issues in Docker and freeze an offline delivery benchmark."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from evals.dev_acceptance.repository_container import boundary_probe, local_image_id
from evals.dev_acceptance.run import save
from .data import CLONE_NAME, load_candidates
from .fetch import _WORK, _read_instance_text
from .prepare_repo_images import image_tag
from .repo_pilot import (BUILD_TASK, DOCKER_TEN_IMAGES, DOCKER_THIRTY, HOLDOUT, REQUESTS_PUBLIC_NODES,
                         TASKS, build_smoke, calibrated, fresh_workspace, run_nodes, venv_python)


def original_suite():
    holdout = json.loads(HOLDOUT.read_text(encoding="utf-8"))
    entries = {k: {"task": list((holdout | TASKS)[k]), "image": image} for k, image in DOCKER_TEN_IMAGES.items()}
    entries.update(json.loads(DOCKER_THIRTY.read_text(encoding="utf-8")))
    return entries


# Public neighboring tests from the clean checkout. The grader applies upstream tests separately.
PUBLIC = {
    "flask": ("tests/test_config.py", "test_config_from_object"),
    "sphinx": ("tests/test_util_docstrings.py", "test_prepare_docstring"),
    "pylint": ("tests/test_pragma_parser.py", "test_simple_pragma"),
    "seaborn": ("test_utils.py", "test_desaturate"),
    "xarray": ("xarray/tests/test_utils.py", "TestDictionaries::test_equivalent"),
    "pytest": ("testing/test_mark_expression.py", "test_empty_is_false"),
}
# Manual assignments for the delivery benchmark. A test-generation assignment
# asks for a reproducing test of the issue, even when the upstream commit was a fix.
FEATURES = {
    "sphinx": {10325, 10819, 10137, 11109, 11502}, "pylint": {5613},
    "seaborn": {3069}, "pytest": {9133, 10371, 11047},
}
REGRESSIONS = {
    "sphinx": {10321, 10427, 10435, 10449, 10457, 10492, 11266, 11312, 11550},
    "pylint": {5743, 5859, 6358, 6506, 7114, 7993},
    "seaborn": {2389, 2576, 2813, 2848, 2946, 3010, 3190, 3407}, "xarray": {6823, 7003, 7150, 7393},
    "pytest": {11217, 9646, 10552, 7521, 8022, 8861, 10758, 11143},
}

# Additional ordinary coding issues whose upstream commits are available locally.
ADDITIONAL = ("pallets__flask-4074", "sphinx-doc__sphinx-10551",
              "mwaskom__seaborn-2813", "mwaskom__seaborn-2979", "mwaskom__seaborn-3407",
              *("pytest-dev__pytest-" + n for n in
              "7499 7521 7648 7985 8022 8861 10758 9956 11041 11143 11148 8428".split()))


def extra_entry(case):
    package = case.repo.split("/")[-1]
    version = case.version
    if package == "sphinx" and version.startswith("5."):
        version = "5.0"  # The four local Sphinx 5.x dependency locks are identical.
    if package == "sphinx" and version == "7.1":
        version = "7.2"
    if package == "flask":
        image = ("openclaw-flask-2.0-eval:3.9" if version == "2.0" else "openclaw-flask-4992-eval:3.11")
    elif package == "pytest":
        image = ("openclaw-pytest-7490-eval:3.9" if version == "6.0" else
                 "openclaw-pytest-8033-eval:3.9" if version.startswith("6.") else
                 "openclaw-pytest7-eval:3.9" if version in ("7.0", "7.1", "7.2") else
                 "openclaw-pytest-11178-eval:3.9")
    else:
        tag = image_tag(f"{package}-{version}")
        image = f"openclaw-{package}-{version}-eval:{tag}"
    number = int(case.instance_id.rsplit("-", 1)[1])
    kind = "fix"
    if number in FEATURES.get(package, ()):
        kind = "feature"
    elif number in REGRESSIONS.get(package, ()):
        kind = "test_generation"
    source = {"pytest": "src", "flask": "src/flask"}.get(package, package)
    tests = {"xarray": "xarray/tests", "pytest": "testing"}.get(package, "tests")
    file, node = PUBLIC[package]
    if package == "seaborn":
        clone = _WORK / "repos" / CLONE_NAME[case.repo]
        if subprocess.run(["git", "-C", str(clone), "cat-file", "-e", case.base_commit + ":tests/test_utils.py"],
                          capture_output=True, timeout=10).returncode:
            tests = "seaborn/tests"
        file = f"{tests}/{file}"
    return {"image": image, "task": [kind, source, tests, file, [file + "::" + node]]
            if kind != "test_generation" else [kind, source, tests, ""]}


def check(case, entry, folder, image, timeout):
    with TemporaryDirectory(prefix="q", dir=folder, ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        ws = fresh_workspace(case, root / "public", root / "grader")
        kind, source, tests, public, *extra = entry["task"]
        smoke = {"public_ok": all((ws.repo_dir / p).is_dir() for p in (source, tests))}
        if case.instance_id == BUILD_TASK:
            public, extra = "tests/test_lowlevel.py", [REQUESTS_PUBLIC_NODES]
        if public and smoke["public_ok"]:
            nodes = extra[0] if extra else [public]
            observed = run_nodes(ws, venv_python(case), nodes, docker_image=image, timeout=timeout,
                                 exact_nodes=True, probe_missing=False)
            smoke["public_ok"] = observed.exit_code == 0 and (
                all(observed.matched.get(n) == "PASSED" for n in nodes) if extra
                else "PASSED" in observed.actual.values())
            smoke["public_exit"] = observed.exit_code
            if not smoke["public_ok"]:
                smoke["public_diagnostic"] = observed.stdout_tail[-2000:]
        # Each test process gets a fresh container with the checkout mounted read-only.
        # For the Requests build gate retain the two workspaces consumed by build_smoke.
        result = calibrated(case, root, docker_image=image, timeout=timeout,
                            baseline_workspace=None if case.instance_id == BUILD_TASK else ws)
        record = {k: result[k] for k in ("id", "base_commit", "eligible", "status", "docker_image_id",
                                           "upstream_tests_sha256", "reference_sha256", "timed_out_stages")}
        for stage in ("before", "reference"):
            trial = result[stage]
            record[stage] = {k: trial[k] for k in ("counts", "exit_code", "duration_s")}
            if not record["eligible"]:
                record[stage]["diagnostic"] = trial["stdout_tail"][-2400:]
        record.update(smoke)
        if result["eligible"] and case.instance_id == BUILD_TASK:
            record["build_ok"] = build_smoke(case, root, result)["passed"]
        if result["eligible"] and not (smoke["public_ok"] and record.get("build_ok", True)):
            record.update(eligible=False, status="public_check_failed")
        return {**record, "entry": entry}


def screen(output, packages, jobs, timeout, tasks=()):
    original = original_suite()
    cases = load_candidates()
    if "additional" in packages:
        cases.extend(c for c in load_candidates(max_patch_files=4, max_f2p=10, max_p2p=130)
                     if c.instance_id in ADDITIONAL)
    output.mkdir(parents=True, exist_ok=True)
    selected = {}
    for case in cases:
        if tasks and case.instance_id not in tasks:
            continue
        package = case.repo.split("/")[-1]
        if case.instance_id in original:
            if "original" not in packages:
                continue
            entry = original[case.instance_id]
        elif package in PUBLIC and (package in packages or case.instance_id in ADDITIONAL):
            entry = extra_entry(case)
        else:
            continue
        selected[case.instance_id] = (case, entry)
    if missing := set(tasks) - selected.keys():
        raise ValueError(f"Cases are outside the selected packages: {sorted(missing)}")
    if selected:
        _read_instance_text(next(iter(selected)))
    scratch = _WORK / "screen"
    scratch.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="rq", dir=scratch, ignore_cleanup_errors=True) as tmp:
        images = {}
        for entry in sorted({e["image"] for _, e in selected.values()}):
            try:
                images[entry] = local_image_id(entry)
                boundary_probe(Path(tmp) / str(len(images)), images[entry])
            except Exception as exc:
                print(entry, str(exc), flush=True)
                images[entry] = None
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = {}
            for name, (case, entry) in selected.items():
                image = images[entry["image"]]
                path = output / (name + ".json")
                if image and path.exists():
                    row = json.loads(path.read_text(encoding="utf-8"))
                    patches = _read_instance_text(name)
                    if (row.get("eligible") and row["base_commit"] == case.base_commit
                            and row["docker_image_id"] == image and row["entry"] == entry
                            and row["upstream_tests_sha256"] == hashlib.sha256(patches["test_patch"].encode()).hexdigest()
                            and row["reference_sha256"] == hashlib.sha256(patches["patch"].encode()).hexdigest()):
                        continue
                if not image:
                    save(path, {"id": name, "eligible": False, "status": "image_unavailable", "entry": entry})
                    continue
                futures[pool.submit(check, case, entry, Path(tmp), image, timeout)] = (name, path)
            for job in as_completed(futures):
                name, path = futures[job]
                try:
                    row = job.result()
                except Exception as exc:
                    row = {"id": name, "eligible": False, "status": "error", "error": str(exc),
                           "entry": selected[name][1]}
                save(path, row)
                print(name, row["status"], flush=True)


def publish(output, destination, retries=()):
    by_id = {}
    for folder in (output, *retries):
        for path in sorted(folder.glob("*__*.json")):
            row = json.loads(path.read_text(encoding="utf-8"))
            previous = by_id.get(row["id"])
            if previous:
                for key in ("base_commit", "upstream_tests_sha256", "reference_sha256"):
                    if key in previous and key in row and previous[key] != row[key]:
                        raise ValueError(f"Conflicting {key} across trials of {row['id']}")
            if row["eligible"] or not previous or not previous["eligible"]:
                by_id[row["id"]] = row
    rows = list(by_id.values())
    if not rows:
        raise ValueError(f"No screening records in {output}")
    original = original_suite()
    passed = {r["id"]: r for r in rows if r["eligible"] and r["public_ok"]}
    cases = {}
    for name in dict.fromkeys([*original, *sorted(passed)]):
        if name not in passed:
            continue
        row = passed[name]
        if (row["before"]["exit_code"], row["reference"]["exit_code"]) != (1, 0):
            raise ValueError(f"Unexpected calibration for {name}")
        cases[name] = {**row["entry"], "base_commit": row["base_commit"], "image_id": row["docker_image_id"],
                       "upstream_tests_sha256": row["upstream_tests_sha256"], "reference_sha256": row["reference_sha256"],
                       "before": row["before"]["counts"], "reference": row["reference"]["counts"]}
    metadata = {"screened": len(rows), "qualified": len(cases), "original30_qualified": len(original.keys() & cases.keys()),
                "workflows": dict(Counter(r["task"][0] for r in cases.values())),
                "repositories": dict(Counter(k.rsplit("-", 1)[0].replace("__", "/") for k in cases)),
                "excluded": {r["id"]: r["status"] for r in rows if r["id"] not in cases}}
    # A line per case keeps the frozen manifest reviewable in version control.
    entries = [f"    {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}" for k, v in cases.items()]
    destination.write_text('{\n  "screening": ' + json.dumps(metadata, indent=2) +
                           ',\n  "cases": {\n' + ',\n'.join(entries) + '\n  }\n}\n', encoding="utf-8")
    print(json.dumps(metadata), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--packages", nargs="+", choices=["original", "additional", *PUBLIC])
    action.add_argument("--publish", type=Path, help="Freeze the successful cases in a suite manifest")
    parser.add_argument("--also-screened", type=Path, action="append", default=[],
                        help="Merge another screening directory on publication, preferring a successful retry")
    parser.add_argument("--task", action="append", default=[])
    parser.add_argument("--jobs", type=int, default=2, choices=range(1, 9))
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    if args.publish:
        publish(args.output, args.publish, args.also_screened)
    else:
        if args.also_screened:
            parser.error("--also-screened requires --publish")
        screen(args.output.resolve(), args.packages, args.jobs, args.timeout, args.task)
