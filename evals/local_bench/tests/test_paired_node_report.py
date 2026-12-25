import sys
from types import SimpleNamespace

import pytest

from evals.local_bench import repo_pilot
from evals.local_bench.repo_compare import summarize_group
from evals.local_bench.regression_report import comparison_fields, render_comparison
from tools.workspace_policy import WorkspacePolicy


def observation(nodeid, outcome, file="tests/test_case.py"):
    return {"file": file, "nodeid": nodeid, "phases": {
        stage: {"outcome": outcome if stage == "call" else "passed", "xfail": False}
        for stage in ("setup", "call", "teardown")}}


def trial(*items, exit_code=0, **kwargs):
    return {"items": list(items), "exit_code": exit_code, **kwargs}


def compare(buggy, fixed, *files):
    return comparison_fields({"changed": files or ["tests/test_case.py"], "trials": {"buggy": buggy, "fixed": fixed}})


def test_join_uses_file_and_full_parametrized_id_and_ignores_order():
    name = r"tests/test_case.py::test_x[a\b|c]"
    a = observation(name, "failed")
    b = observation(name, "passed", "tests/other.py")
    result = compare(trial(a, b, exit_code=1),
                     trial({**b, "phases": a["phases"]}, {**a, "phases": b["phases"]}, exit_code=1),
                     a["file"], b["file"])
    assert result["node_comparison"]["counts"] == {"failed_to_passed": 1, "passed_to_failed": 1}
    assert result["has_distinguishing_test"] is True
    assert "&#124;" in render_comparison({"passed": False, **result})


@pytest.mark.parametrize("fixed,status,side", [
    (trial(exit_code=5), "no_tests", "missing"),
    (trial(exit_code=2, collection_errors=["tests/test_case.py"]), "collection_error", "not_observed"),
    (trial(exit_code=-1, timed_out=True), "timeout", "not_observed"),
    ({}, "not_run", "not_observed"),
])
def test_incomplete_trials(fixed, status, side):
    r = compare(trial(observation("t", "failed"), exit_code=1), fixed)
    assert r["has_distinguishing_test"] is None
    report = r["node_comparison"]
    assert report["runs"]["fixed"]["status"] == status
    assert report["nodes"][0]["fixed"]["status"] == side
    assert report["counts"] == {"not_comparable": 1}


def test_do_not_pair_ambiguous_or_undelivered_nodes():
    a, b = observation("t", "failed"), observation("t", "passed")
    extra = observation("other", "failed", "tests/other.py")
    r = compare(trial(a, a, extra, exit_code=1), trial(b, {**extra, "phases": b["phases"]}))
    assert r["has_distinguishing_test"] is None
    assert [n["buggy"]["status"] for n in r["node_comparison"]["nodes"]] == ["duplicate"]
    assert comparison_fields({"reason": "no changed files"})["has_distinguishing_test"] is False
    assert comparison_fields({"measurement_error": "timeout"})["has_distinguishing_test"] is None


def test_ab_summary_uses_only_pairs_with_two_known_observations():
    def row(value):
        return {"id": "task", "artifact_passed": False, "workflow_done": True, "agent": {"outcome": "done"},
                "grade": {"has_distinguishing_test": value}}
    summary = summarize_group([(row(False), row(True)), (row(True), row(None))])
    assert summary["artifact_passed"]["candidate_pass"] == 0
    assert summary["has_distinguishing_test"] == {"comparable_pairs": 1, "unknown_pairs": 1,
        "baseline_pass": 0, "candidate_pass": 1, "candidate_only": 1, "baseline_only": 0}


def test_real_grading_exposes_both_metrics_and_failure_locations(tmp_path, monkeypatch):
    def checkout(case, root, grader):
        root.mkdir(parents=True)
        (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        (root / "value.py").write_text("value = 0\n", encoding="utf-8")
        return SimpleNamespace(repo_dir=root, grader_dir=grader, package_root=".")

    def fix(target, patch_name):
        (target.repo_dir / "value.py").write_text("value = 1\n", encoding="utf-8")

    monkeypatch.setattr(repo_pilot, "fresh_workspace", checkout)
    monkeypatch.setattr(repo_pilot, "apply_patch", fix)
    ws = checkout(None, tmp_path / "source", tmp_path)
    before = repo_pilot.manifest(ws.repo_dir)
    file = ws.repo_dir / "tests/test_case.py"
    file.parent.mkdir()
    file.write_text(
        "from value import value\nimport pytest\n"
        "def test_target(): assert value == 1\n"
        "def test_overstrict(): assert value == 2\n"
        "@pytest.mark.skip\ndef test_skip(): pass\n"
        "@pytest.mark.xfail\ndef test_xfail(): assert False\n"
        "@pytest.mark.xfail\ndef test_xpass(): pass\n"
        "@pytest.mark.xfail(strict=True)\ndef test_strict_xpass(): pass\n"
        "@pytest.fixture\ndef fixture_error(): raise ValueError()\n"
        "def test_bad_fixture(fixture_error): pass\n"
        "@pytest.fixture\ndef bad_teardown():\n    yield\n    assert False\n"
        "def test_bad_teardown(bad_teardown): pass\n", encoding="utf-8")
    folder = tmp_path / "grading"
    grade = repo_pilot.grade_changes(None, ws, before, WorkspacePolicy("value.py", True, (), ("tests",)),
                                     folder, sys.executable)
    assert not grade["passed"] and grade["has_distinguishing_test"] is True
    rows = {n["nodeid"].split("::")[-1]: n for n in grade["node_comparison"]["nodes"]}
    assert rows["test_target"]["transition"] == "failed_to_passed"
    assert rows["test_overstrict"]["fixed"]["failure_locations"]["call"] == {"file": "tests/test_case.py", "line": 4}
    assert [rows["test_" + name]["fixed"]["status"] for name in ("skip", "xfail", "xpass", "strict_xpass")] == [
        "skipped", "xfailed", "xpassed", "strict_xpass"]
    assert rows["test_bad_fixture"]["buggy"]["phases"]["setup"] == "failed"
    assert rows["test_bad_teardown"]["fixed"]["phases"]["teardown"] == "failed"
    assert "call tests/test_case.py:4" in (folder / "test_comparison.md").read_text(encoding="utf-8")

    file.write_text("def bad syntax\n", encoding="utf-8")
    run = repo_pilot.generated_test_trial(ws, sys.executable, ["tests/test_case.py"], folder / "syntax.json")
    assert run["collection_errors"] == ["tests/test_case.py"]
