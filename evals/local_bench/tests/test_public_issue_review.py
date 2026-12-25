import json

import pytest

from evals.local_bench import review_public_issues as review


@pytest.mark.parametrize(("base", "submission", "reference", "expected"), [
    ("expected_behavior", "expected_behavior", "expected_behavior", "baseline_unconfirmed"),
    ("reported_bug", "unusable_execution", "expected_behavior", "inspect_observations"),
    ("reported_bug", "expected_behavior", "timeout", "inspect_observations"),
    ("reported_bug", "reported_bug", "reported_bug", "both_retain_example_symptom"),
    ("reported_bug", "expected_behavior", "reported_bug", "example_passes_reference_differs"),
    ("reported_bug", "expected_behavior", "expected_behavior", "example_passes_hidden_fails"),
])
def test_review_preserves_missing_or_conflicting_controls(base, submission, reference, expected):
    trials = {k: {"status": v} for k, v in zip(("base", "submission", "reference"), (base, submission, reference))}
    assert review.verdict(trials) == expected


def test_summary_rejects_evidence_from_a_different_submission(tmp_path):
    case = "psf__requests-5087"
    folder = tmp_path / case
    folder.mkdir()
    (folder / "public.json").write_bytes(b"{}")
    trials = {k: {"status": "expected_behavior"} for k in ("base", "submission", "reference")}
    row = {"id": case, "archive": tmp_path.name, "probe_sha256": {review.PROBE.name: review.digest(review.PROBE.read_bytes())},
           "public_config_sha256": review.digest(b"{}"), "artifacts": {"a.py": "archived-digest"}, "trials": trials,
           "verdict": review.verdict(trials), "historical_failed_targets": ["target"], "historical_passed_regressions": 1}
    (tmp_path / (case + ".json")).write_text(json.dumps(row), encoding="utf-8")
    task = {"id": case, "agent": {"completion": {"artifacts": row["artifacts"]}},
            "grade": {"trials": {"submission": {"target": {"target": "FAILED"}, "regression": {"reg": "PASSED"}}}}}
    review.summarize(tmp_path, tmp_path, [task])
    assert case in (tmp_path / "summary.md").read_text(encoding="utf-8")
    task["agent"]["completion"]["artifacts"] = {"a.py": "another-digest"}
    with pytest.raises(ValueError, match="Stale review"):
        review.summarize(tmp_path, tmp_path, [task])
