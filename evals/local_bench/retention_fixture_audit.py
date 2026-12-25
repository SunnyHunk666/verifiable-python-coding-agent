"""Compare the archived #10442 implementations with one fixture change and independently grade the corrected default."""
import argparse
import ast
from hashlib import sha256
from pathlib import Path
import re
import tempfile

from evals.dev_acceptance.repository_runtime import public_validation_runner
from evals.dev_acceptance.run import save
from evals.local_bench.fetch import apply_patch
from evals.local_bench.replay_implementation_evidence import ARCHIVE
from evals.local_bench.repo_pilot import acceptance, fresh_workspace, load_candidates
from evals.local_bench.review_failed_regressions import REPORTS, read


ISSUE = "pytest-dev__pytest-10442"
TEST = "testing/test_tmpdir.py"
CONTROL = "historical_with_corrected_default"
PERMISSIONS = [TEST + "::test_tmp_path_factory_create_directory_with_safe_permissions",
               TEST + "::test_tmp_path_factory_fixes_up_world_readable_permissions"]


def run_selected(ws, repo, folder, nodes):
    runner = public_validation_runner(ws.repo_dir, {**repo, "public_nodes": nodes}, folder, failure_locations=True)
    result = runner("python -m pytest -q " + TEST, ws.repo_dir, 60)
    record = getattr(result, "observation", {})
    items = record.get("items", [])
    if (sorted(item["nodeid"] for item in items) != sorted(nodes) or record["collection_errors"]
            or any("call" not in item["phases"] for item in items) or result.code not in (0, 1)):
        raise RuntimeError(f"Incomplete public test run: {result}")
    return {"exit": result.code, "items": items, "output": result.output}


def verify_fixture_edit(original, updated):
    tree = ast.parse(updated)
    fixture, = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "FakeConfig"]
    method, = [node for node in fixture.body if isinstance(node, ast.FunctionDef) and node.name == "getini"]
    fixture.body.remove(method)
    if ast.dump(tree) != ast.dump(ast.parse(original)):
        raise ValueError("Fixture control changed more than FakeConfig.getini")


def audit(output):
    case = next(c for c in load_candidates(repos=["pytest-dev/pytest"]) if c.instance_id == ISSUE)
    archive = ARCHIVE / ISSUE
    earlier = REPORTS / "delivery_audit02"
    calibration = read(archive / "calibration.json")
    evidence = read(earlier / "calibration.json")["cases"][ISSUE]
    runtime = read(earlier / "runtime.json")["cases"][ISSUE]
    repo = read(archive / "public.json")["repository_workflow"]
    original_grade = next(t["grade"] for t in read(ARCHIVE / "results.json")["tasks"] if t["id"] == ISSUE)
    upstream = (archive / "grader/upstream-tests.patch").read_bytes()
    if (sha256(upstream).hexdigest() != calibration["upstream_tests_sha256"]
            or not case.base_commit == evidence["base_commit"] == calibration["base_commit"]
            or not repo["docker_image"] == evidence["image"] == calibration["docker_image_id"]):
        raise ValueError("Archived experiment inputs do not match")
    # The first upstream hunk adds FakeConfig.getini. No new tests enter the fixture comparison.
    hunks = list(re.finditer(rb"^@@ ", upstream, re.MULTILINE))
    fixture_patch = upstream[:hunks[1].start()]
    report = {"issue": ISSUE, "model_calls": 0, "base_commit": case.base_commit, "image": evidence["image"],
              "archive": ARCHIVE.name, "public_nodes": repo["public_nodes"], "fixture_patch": fixture_patch.decode(),
              "upstream_tests_sha256": calibration["upstream_tests_sha256"], "versions": {}}
    output.mkdir(parents=True, exist_ok=False)
    for name in ("agent", CONTROL, "reference"):
        source = "reference" if name == "reference" else "agent"
        archive_root = archive / ("reference/workspace" if source == "reference" else "agent_workspace")
        with tempfile.TemporaryDirectory(dir=output) as tmp:
            folder = Path(tmp)
            ws = fresh_workspace(case, folder / "workspace", folder)
            digests = {}
            for path, digest in evidence["versions"][source]["changed"].items():
                data = (archive_root / path).read_bytes()
                if sha256(data).hexdigest() != digest:
                    raise ValueError(f"Archived implementation changed: {path}")
                if name == CONTROL and path == "src/_pytest/tmpdir.py":
                    if data.count(b'default="all",') != 1:
                        raise ValueError("Ambiguous config default")
                    data = data.replace(b'default="all",', b'default="failed",')
                (ws.repo_dir / path).write_bytes(data)
                digests[path] = sha256(data).hexdigest()
            test_file = ws.repo_dir / TEST
            original = test_file.read_bytes()
            prior = runtime[name]
            behavior = (evidence["versions"]["reference"]["runs"][0] if name == "reference"
                        else prior["receipt"]["current"])
            row = report["versions"][name] = {"implementation_sha256": digests,
                    "archived_public_behavior": behavior["status"], "archived_original_suite": prior["verification"]}
            (folder / "fixture.patch").write_bytes(fixture_patch)
            apply_patch(ws, "fixture.patch")
            verify_fixture_edit(original, test_file.read_bytes())
            row["fixture_only_suite"] = run_selected(ws, repo, folder, repo["public_nodes"])
            test_file.write_bytes(original)
            if name != "reference":
                row["original_permission_tests"] = run_selected(ws, repo, folder, PERMISSIONS)
            if name != "agent":
                (folder / "upstream-tests.patch").write_bytes(upstream)
                apply_patch(ws, "upstream-tests.patch")
            if name == CONTROL:
                _, full = acceptance(case, ws, Path(repo["python"]), docker_image=repo["docker_image"])
                if (full["timed_out"] or full["unmatched"] or full["exit_code"] not in (0, 1)
                        or any(v not in ("PASSED", "FAILED") for group in ("target", "regression") for v in full[group].values())):
                    raise RuntimeError("Incomplete upstream grade")
                row["upstream"] = full
                failed = [node for group in ("target", "regression") for node, verdict in full[group].items() if verdict == "FAILED"]
                if failed:
                    row["upstream_failed_nodes_replay"] = run_selected(ws, repo, folder, failed)
            else:
                row["archived_upstream"] = (calibration["reference"] if name == "reference"
                                            else original_grade["trials"]["submission"])
                if name == "reference":
                    row["upstream_permission_tests"] = run_selected(ws, repo, folder, PERMISSIONS)
            if any(sha256((ws.repo_dir / path).read_bytes()).hexdigest() != digest for path, digest in digests.items()):
                raise RuntimeError("Implementation changed during fixture comparison")
            print(name, "fixture suite exit", row["fixture_only_suite"]["exit"],
                  "upstream", (row.get("upstream") or row.get("archived_upstream"))["counts"], flush=True)
        save(output / "results.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    audit(parser.parse_args().output.resolve())
