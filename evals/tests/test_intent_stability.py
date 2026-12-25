import json
from pathlib import Path

import pytest

from evals.intent_stability import agreement, summarize
from evals.intent_interpretation import compare


def attempt(delivery, *, correct=True, readiness="ready"):
    return {"reading": None if delivery is None else {"deliveries": [{"value": delivery}]},
            "axes": {"actual_readiness": readiness, "delivery_correct": correct,
                     "readiness_correct": True}}


def test_repeat_agreement_separates_wrong_disagreement_and_rejections():
    answer = attempt("answer")
    wrong = attempt("workspace_change", correct=False)
    assert agreement([answer, answer]) == "same_correct"
    assert agreement([wrong, wrong]) == "same_wrong"
    assert agreement([answer, wrong]) == "different"
    assert agreement([answer, attempt("answer", readiness="clarify")]) == "different"
    assert agreement([answer, attempt(None)]) == "incomplete"
    assert agreement([attempt(None), attempt(None)]) == "incomplete"


def test_stability_suite_is_paired_and_uses_no_offline_calls():
    report = compare(suite="stability")
    summary = summarize([report, report])
    assert summary["model_calls"] == 0
    assert summary["attempts"] == 2 * len(report["rows"])
    assert sum(summary["exact_repeat"].values()) == len(report["rows"])
    assert sum(summary["paraphrase"].values()) == len(report["rows"])
    assert summary["exact_repeat"]["incomplete"] == report["summary"]["all"]["candidate"]["abstentions"]
    with pytest.raises(ValueError, match="dataset_sha256"):
        summarize([report, {**report, "dataset_sha256": "different"}])
    with pytest.raises(ValueError, match="missing or duplicate"):
        summarize([report, {**report, "rows": report["rows"][:-1]}])


def test_probe_wordings_not_reused_from_previous_intent_suites():
    data = Path(__file__).resolve().parents[1] / "data"
    previous = set()
    for name in ["intent_interpretation.jsonl", "intent_interpretation_fresh.jsonl", "intent_interpretation_contract.jsonl"]:
        previous.update(tuple(json.loads(line)["turns"]) for line in (data / name).read_text(encoding="utf-8").splitlines())
    turns = [tuple(json.loads(line)["turns"]) for line in (data / "intent_interpretation_stability.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(turns) == len(set(turns))
    assert previous.isdisjoint(turns)
