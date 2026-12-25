"""Calibrate public examples on clean base, reference and archived Agent code."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import urllib.request

from evals.dev_acceptance.public_examples import CLEANUP, STEPWISE, SUBDOMAIN
from evals.dev_acceptance.delivery_examples import BLACK_CACHE, BLACK_LOCK, DELIVERY_CASES, PUBLIC_CASES
from evals.dev_acceptance.public_reproduction import PROFILES, observe
from evals.dev_acceptance.repository_container import command
from evals.dev_acceptance.run import save
from evals.local_bench.fetch import apply_patch
from evals.local_bench.replay_implementation_evidence import ARCHIVE
from evals.local_bench.repo_pilot import fresh_workspace, load_candidates, manifest
from evals.local_bench.review_failed_regressions import read


CASES = {"pytest-dev__pytest-8033": CLEANUP, "pallets__flask-4935": SUBDOMAIN, "pytest-dev__pytest-9064": STEPWISE}


def cache_black_fixtures():
    """Prepare the offline cache on explicit request, without installing any packages."""
    BLACK_CACHE.mkdir(parents=True, exist_ok=True)
    for name, digest in BLACK_LOCK.items():
        target = BLACK_CACHE / name
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            continue
        package, version = ("pytest-black", "0.3.12") if name.endswith(".tar.gz") else name.split("-")[:2]
        with urllib.request.urlopen(f"https://pypi.org/pypi/{package}/{version}/json", timeout=30) as response:
            release = json.load(response)
        entry = next(a for a in release["urls"] if a["filename"] == name and a["digests"]["sha256"] == digest)
        with urllib.request.urlopen(entry["url"], timeout=60) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Downloaded fixture hash mismatch: {name}")
        target.write_bytes(data)


def unittest_control(root, repo):
    driver = '''
import json, os, sys, tempfile, unittest
from pathlib import Path
os.chdir(tempfile.mkdtemp())
Path("test_example.py").write_text(sys.argv[1], encoding="utf-8")
from test_example import MyTest
result = unittest.TestResult()
unittest.defaultTestLoader.loadTestsFromTestCase(MyTest).run(result)
print(json.dumps(dict(tests=result.testsRun, success=result.wasSuccessful(),
    events=Path("events").read_text().splitlines(), errors=[text for _, text in result.errors],
    failures=[text for _, text in result.failures])))
'''
    argv = command(root, repo["docker_image"], ["-c", driver, PROFILES[CLEANUP]], 25, package_root=repo["package_root"])
    result = json.loads(subprocess.check_output(argv, timeout=30, text=True, encoding="utf-8"))
    errors = result["failures"] + result["errors"]
    if (result["tests"] != 1 or result["success"] or result["events"] != ["body", "cleanup"]
            or len(errors) != 1 or "AssertionError: public cleanup failure" not in errors[0]):
        raise RuntimeError(f"Unconfirmed unittest cleanup behavior: {result}")
    return result


def calibrate(output, delivery_audit=False):
    output.mkdir(parents=True, exist_ok=True)
    cases = {c.instance_id: c for c in load_candidates(repos=["pytest-dev/pytest", "pallets/flask"])}
    grades = {t["id"]: t["grade"] for t in read(ARCHIVE / "results.json")["tasks"]}
    report = {"archive": ARCHIVE.name, "model_calls": 0, "repeats_per_cell": 2, "cases": {}}
    selected = DELIVERY_CASES if delivery_audit else CASES
    if delivery_audit:
        report["pytest_black_fixtures"] = BLACK_LOCK
        report["retention_proposal"] = "https://github.com/pytest-dev/pytest/issues/8141#issuecomment-1278960826"
    for issue, profile in selected.items():
        archive = ARCHIVE / issue
        repo = read(archive / "public.json")["repository_workflow"]
        recorded = read(archive / "calibration.json")
        if (repo["docker_image"] != recorded["docker_image_id"] or cases[issue].base_commit != recorded["base_commit"]
                or hashlib.sha256((archive / "grader/reference.patch").read_bytes()).hexdigest() != recorded["reference_sha256"]):
            raise ValueError("Calibration provenance mismatch")
        grade = grades[issue]
        artifacts = {k.replace("\\", "/"): v for k, v in read(archive / "agent.json")["completion"]["artifacts"].items()}
        if set(artifacts) != set(grade["changed"]) or grade["scope_violations"]:
            raise ValueError("Unexpected archived delivery scope")
        case = report["cases"][issue] = {"profile": profile, "base_commit": recorded["base_commit"],
            "image": repo["docker_image"], "reference_patch_sha256": recorded["reference_sha256"],
            "archived_artifacts": artifacts, "public_example": (PUBLIC_CASES if delivery_audit else PROFILES)[profile], "versions": {},
            "historical_upstream": {"passed": grade["passed"], "targets": grade["trials"]["submission"]["target"]}}
        for side in ("base", "reference", "agent"):
            with tempfile.TemporaryDirectory(dir=output) as temporary:
                ws = fresh_workspace(cases[issue], Path(temporary) / "workspace", archive / "grader")
                before = manifest(ws.repo_dir)
                if side == "reference":
                    apply_patch(ws, "reference.patch")
                elif side == "agent":
                    for name, digest in artifacts.items():
                        data = (archive / "agent_workspace" / name).read_bytes()
                        if hashlib.sha256(data).hexdigest() != digest:
                            raise ValueError(f"Archived artifact digest mismatch: {name}")
                        dest = ws.repo_dir / name
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(data)
                after = manifest(ws.repo_dir)
                if profile == CLEANUP and side == "base":
                    case["stdlib_control"] = unittest_control(ws.repo_dir, repo)
                runs = [observe(ws.repo_dir, repo, profile, None) for _ in range(report["repeats_per_cell"])]
                case["versions"][side] = {"changed": {p: after.get(p) for p in sorted(before.keys() | after.keys())
                                                      if before.get(p) != after.get(p)}, "runs": runs}
                print(issue, side, [r["status"] for r in runs], flush=True)
            save(output / "calibration.json", report)
        case["qualified"] = all(
            all(r["status"] == expected for r in case["versions"][side]["runs"])
            for side, expected in (("base", "reported_bug"), ("reference", "expected_behavior")))
        save(output / "calibration.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--delivery-audit", action="store_true")
    parser.add_argument("--prepare-black-cache", action="store_true", help="Fetch and verify missing public assets before the audit")
    args = parser.parse_args()
    if args.prepare_black_cache:
        cache_black_fixtures()
    calibrate(args.output.resolve(), args.delivery_audit)
