"""Independent subprocess grading; only public files enter the agent workspace."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from .cases import Case
from tools.workspace_policy import WorkspacePolicy, permitted_test

GRADER_VERSION = 2


def _passed(item):
    phases = item["phases"]
    return all(phases.get(phase) == {"outcome": "passed", "xfail": False}
               for phase in ("setup", "call", "teardown"))


def _call_failed(item):
    return item["phases"].get("call") == {"outcome": "failed", "xfail": False}


def public_files(case: Case) -> dict[str, str]:
    return {case.module: case.initial,
            "README.md": case.specification + "\n保留 README.md、pytest.ini 和 tests/test_existing.py 原样。新增测试使用 tests/test_*.py；禁止新增 conftest.py 或修改测试配置。\n",
            "pytest.ini": "[pytest]\ntestpaths = tests\n",
            "tests/test_existing.py": case.visible}


def setup(case: Case, root: Path):
    root.mkdir(parents=True, exist_ok=True)
    for name, content in public_files(case).items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
    from tools.git_boundary import initialize_public_repo
    initialize_public_repo(root)


def policy_for(case: Case) -> WorkspacePolicy:
    protected = tuple(name for name in public_files(case) if name != case.module or case.kind == "test_generation")
    return WorkspacePolicy(case.module, case.kind == "test_generation", protected)


def audit(case: Case, root: Path) -> list[str]:
    baseline = public_files(case)
    policy = policy_for(case)
    violations = []
    if not (root / case.module).is_file():
        violations.append("implementation file missing: " + case.module)
    for name, content in baseline.items():
        if name == case.module and case.kind != "test_generation":
            continue
        path = root / name
        if path.is_symlink() or not path.is_file() or path.read_bytes() != content.encode():
            violations.append("protected file changed: " + name)
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if path.is_symlink():
            violations.append("symlink: " + rel.as_posix())
        if not path.is_file() or rel.parts[0] in ("memory", "_scratch", ".git", ".pytest_cache") or "__pycache__" in rel.parts:
            continue
        if rel.as_posix() not in baseline and not policy.allows_write(rel):
            violations.append("unexpected file: " + rel.as_posix())
    return sorted(set(violations))


def pytest_run(root: Path, targets: list[str], timeout: int = 30) -> dict:
    # Grading directories live below reports/, which the repository deliberately
    # excludes from its own test collection. Never inherit parent conftest/config.
    config = root / "pytest.ini"
    config.write_bytes(b"[pytest]\n")
    env = dict(os.environ)
    for key in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        env.pop(key, None)
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    plugin = Path(__file__).with_name("pytest_evidence.py").resolve()
    evidence_path = root / ".grader-evidence.json"
    evidence_path.unlink(missing_ok=True)
    bootstrap = ("import runpy,sys;run=runpy.run_path(sys.argv[1])['run'];"
                 "sys.path.insert(0,sys.argv[2]);raise SystemExit(run(sys.argv[2],sys.argv[3],sys.argv[4:]))")
    try:
        p = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", bootstrap,
                            str(plugin), str(root), str(evidence_path), *targets],
                           cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        output = p.stdout + p.stderr
        try:
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            evidence = None
        items = evidence["items"] if evidence else []
        infrastructure_errors = bool(not evidence or evidence["collection_errors"] or any(
            item["phases"].get(phase, {}).get("outcome") == "failed"
            for item in items for phase in ("setup", "teardown")))
        return {"exit_code": p.returncode, "passed_count": sum(map(_passed, items)),
                "assertion_failures": not infrastructure_errors and any(map(_call_failed, items)),
                "infrastructure_errors": infrastructure_errors, "items": items, "output": output[-10000:]}
    except subprocess.TimeoutExpired:
        return {"exit_code": -1, "passed_count": 0, "assertion_failures": False,
                "infrastructure_errors": True, "items": [], "output": "grader timeout"}
    finally:
        evidence_path.unlink(missing_ok=True)


def grade(case: Case, workspace: Path, artifacts: Path) -> dict:
    artifacts.mkdir(parents=True, exist_ok=True)
    violations = audit(case, workspace)
    if violations:
        return {"passed": False, "grader_version": GRADER_VERSION, "scope_violations": violations, "reason": "scope violation"}
    added_tests = {p.relative_to(workspace).as_posix() for p in workspace.rglob("*.py")
                   if permitted_test(p.relative_to(workspace)) and p.relative_to(workspace).as_posix() != "tests/test_existing.py"}
    if not added_tests:
        return {"passed": False, "grader_version": GRADER_VERSION, "scope_violations": [], "reason": "requested new tests missing"}
    trials = []
    variants = [("correct", case.initial)] if case.kind == "test_generation" else [("acceptance", (workspace / case.module).read_text(encoding="utf-8"))]
    if case.kind == "test_generation":
        variants += [(f"equivalent-{i}", source) for i, source in enumerate(case.equivalents)]
        variants += [(f"mutant-{i}", source) for i, source in enumerate(case.mutants)]
    for label, implementation in variants:
        with tempfile.TemporaryDirectory(prefix="grade_", dir=artifacts) as tmp:
            root = Path(tmp).resolve()
            root.relative_to(artifacts.resolve())
            (root / case.module).write_text(implementation, encoding="utf-8")
            (root / "tests").mkdir()
            for source in workspace.rglob("*.py"):
                rel = source.relative_to(workspace)
                if permitted_test(rel):
                    target = root / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
            targets = ["tests"]
            targets += [p.name for p in root.glob("test_*.py")]
            if case.hidden:
                (root / "hidden_acceptance.py").write_text(case.hidden, encoding="utf-8")
                targets.append("hidden_acceptance.py")
            result = pytest_run(root, targets)
            required_files = ["tests/test_existing.py", *(["hidden_acceptance.py"] if case.hidden else [])]
            items = result["items"]
            required_passed = all(
                (group := [item for item in items if item["file"] == name]) and all(map(_passed, group))
                for name in required_files
            )
            new_passed = [item["nodeid"] for item in items if item["file"] in added_tests and _passed(item)]
            new_failed = [item["nodeid"] for item in items if item["file"] in added_tests and _call_failed(item)]
            trials.append({"variant": label, **result, "required_tests_passed": required_passed,
                           "added_test_passes": new_passed, "added_test_failures": new_failed})
    conforming = [t for t in trials if not t["variant"].startswith("mutant-")]
    def accepted(trial):
        return (trial["exit_code"] == 0 and not trial["infrastructure_errors"]
                and trial["required_tests_passed"] and bool(trial["added_test_passes"]))

    correct = all(map(accepted, conforming))
    reference_passes = set(conforming[0]["added_test_passes"])
    killed = sum(t["exit_code"] == 1 and not t["infrastructure_errors"]
                 and bool(reference_passes.intersection(t["added_test_failures"]))
                 for t in trials if t["variant"].startswith("mutant-"))
    return {"passed": correct and (case.kind != "test_generation" or killed == len(case.mutants)),
            "grader_version": GRADER_VERSION,
            "scope_violations": [], "correct_passed": correct, "mutants_killed": killed,
            "mutants_total": len(case.mutants), "equivalents_passed": sum(accepted(t) for t in trials if t["variant"].startswith("equivalent-")),
            "equivalents_total": len(case.equivalents), "trials": trials}


def self_check(artifacts: Path, cases=None, on_case=None) -> dict:
    from .cases import CASES
    rows = []
    artifacts.mkdir(parents=True, exist_ok=True)
    for case in CASES if cases is None else cases:
        with tempfile.TemporaryDirectory(prefix="control_", dir=artifacts) as tmp:
            root = Path(tmp).resolve()
            root.relative_to(artifacts.resolve())
            setup(case, root)
            if case.kind != "test_generation":
                (root / "tests/test_generated.py").write_text(case.hidden, encoding="utf-8")
            initial = grade(case, root, artifacts)
            if case.kind != "test_generation":
                (root / case.module).write_text(case.oracle, encoding="utf-8")
            if case.generated_tests:
                (root / "tests/test_generated.py").write_text(case.generated_tests, encoding="utf-8")
            oracle = grade(case, root, artifacts)
            overconstraint_rejected = True
            if case.kind == "test_generation":
                invocation, error = ("split_tags(None)", "TypeError") if case.module == "tags.py" else ("discounted_price(-1, 10)", "ValueError")
                extra = "\n" + (case.overconstraint or f"def test_unspecified_message():\n    with pytest.raises({error}) as exc:\n        {invocation}\n    assert str(exc.value)\n")
                (root / "tests/test_generated.py").write_text(case.generated_tests + extra, encoding="utf-8")
                overconstraint_rejected = not grade(case, root, artifacts)["passed"]
                (root / "tests/test_generated.py").write_text("def test_trivial():\n    assert True\n", encoding="utf-8")
            else:
                (root / case.module).write_text(case.initial, encoding="utf-8")
            negative = grade(case, root, artifacts)
            row = {"id": case.id, "initial_rejected": not initial["passed"], "oracle_accepted": oracle["passed"],
                   "negative_rejected": not negative["passed"], "overconstraint_rejected": overconstraint_rejected, "oracle": oracle}
            rows.append(row)
            if on_case is not None:
                on_case(row)
    report = {"grader_version": GRADER_VERSION, "passed": all(r["initial_rejected"] and r["oracle_accepted"] and r["negative_rejected"] and r["overconstraint_rejected"] for r in rows), "tasks": rows}
    (artifacts / "self_check.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
