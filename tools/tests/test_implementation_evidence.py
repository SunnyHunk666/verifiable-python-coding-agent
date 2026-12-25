from copy import deepcopy
from types import SimpleNamespace

import pytest

from evals.local_bench.implementation_evidence import compare_trials, measure, receipt_current


FILE = "tests/test_change.py"
IMAGE = "sha256:" + "a" * 64


def trial(status, node="test_case"):
    item = {"file": FILE, "nodeid": f"{FILE}::{node}",
            "phases": {s: {"outcome": status if s == "call" else "passed", "xfail": False}
                       for s in ("setup", "call", "teardown")}}
    if status == "failed":
        item["failure_kind"] = "assertion"
    return {"exit_code": int(status == "failed"), "items": [item], "collection_errors": []}


@pytest.mark.parametrize("first,second,expected", [
    ("failed", "passed", "distinguishes_change"), ("passed", "passed", "passes_both"),
    ("failed", "failed", "both_failed"), ("passed", "failed", "submission_regressed"),
])
def test_compare_body_outcomes(first, second, expected):
    assert compare_trials(trial(first), trial(second), [FILE])["verdict"] == expected


@pytest.mark.parametrize("problem", ["collection", "teardown", "skip", "xfail", "different", "duplicate", "timeout"])
def test_unusable_runs_do_not_earn_evidence(problem):
    a, b = trial("failed"), trial("passed")
    item = b["items"][0]
    if problem == "collection":
        b["collection_errors"].append(FILE)
    elif problem == "teardown":
        item["phases"]["teardown"]["outcome"] = "failed"
    elif problem == "timeout":
        b.update(timed_out=True, exit_code=-1)
    elif problem == "different":
        b["items"] = trial("passed", "renamed")["items"]
    elif problem == "duplicate":
        b["items"].append(deepcopy(item))
    else:
        extra = trial("skipped" if problem == "skip" else "passed", "extra")["items"][0]
        extra["phases"]["call"]["xfail"] = problem == "xfail"
        for side in (a, b):
            side["items"].append(extra)
    result = compare_trials(a, b, [FILE])
    assert result["verdict"] == ("different_tests" if problem == "different" else "unusable_execution")


def test_pair_receipt_checks_bytes_and_interrupted_execution(tmp_path, monkeypatch):
    spaces = []
    for label in ("base", "submitted"):
        ws = tmp_path / label
        (ws / "tests").mkdir(parents=True)
        (ws / FILE).write_text("def test_case(): pass", encoding="utf-8")
        (ws / "app.py").write_text(label, encoding="utf-8")
        spaces.append(SimpleNamespace(repo_dir=ws, package_root="."))
    base, submitted = spaces

    def execute(ws, *args, **kwargs):
        return trial("failed" if ws is base else "passed")

    monkeypatch.setattr("evals.local_bench.implementation_evidence.generated_test_trial", execute)
    first = measure(base, submitted, [FILE], IMAGE, tmp_path / "run1")
    assert receipt_current(first, base, submitted, [FILE], IMAGE)
    assert not receipt_current(first, base, submitted, [FILE], "sha256:" + "b" * 64)
    (submitted.repo_dir / FILE).write_text("def test_other(): pass", encoding="utf-8")
    assert not receipt_current(first, base, submitted, [FILE], IMAGE)
    with pytest.raises(ValueError, match="same submitted test bytes"):
        measure(base, submitted, [FILE], IMAGE, tmp_path / "mismatch")
    (submitted.repo_dir / FILE).write_bytes((base.repo_dir / FILE).read_bytes())

    def changing_run(ws, *args, **kwargs):
        if ws is base:
            (submitted.repo_dir / "app.py").write_text("edited", encoding="utf-8")
        return execute(ws)

    monkeypatch.setattr("evals.local_bench.implementation_evidence.generated_test_trial", changing_run)
    interrupted = measure(base, submitted, [FILE], IMAGE, tmp_path / "run2")
    assert interrupted["verdict"] == "inputs_changed"
    assert not receipt_current(first, base, submitted, [FILE], IMAGE)
    (submitted.repo_dir / "app.py").write_text("submitted", encoding="utf-8")
    assert not receipt_current(interrupted, base, submitted, [FILE], IMAGE)
