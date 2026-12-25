from copy import deepcopy

from evals.requirement_acceptance import cases, match_requirements, score_requirements


def test_frozen_suite_has_grounded_distinct_labels():
    suite = cases()
    assert len(suite) == len({c["id"] for c in suite}) == 30
    assert len({tuple(c["turns"]) for c in suite}) == 30
    for case in suite:
        expected = case["expected"]
        assert len(expected["requirements"]) >= 2
        text = "\n".join(case["turns"])
        for requirement in expected["requirements"]:
            assert all(anchor in text for anchor in requirement["contains"])
            assert not requirement["file"] or requirement["file"] in text
            if "symbol" in requirement:
                assert requirement["symbol"] in text


def test_distinct_requirements_cannot_be_satisfied_by_a_single_broad_claim():
    expected = cases()[0]["expected"]["requirements"]
    broad = {"kind": "modify", "file": "reader.py", "symbol": "normalize",
             "value": "去除首尾空格并统一转小写", "quote": "去除首尾空格并统一转小写"}
    assert match_requirements(expected, [broad, broad])["matched"] == 1
    atomic = [{**broad, "value": item["contains"][0], "quote": item["contains"][0]} for item in expected]
    assert match_requirements(expected, atomic)["matched"] == 2
    atomic[1]["symbol"] = "other"
    grade = match_requirements(expected, atomic)
    assert grade["matched"] == 1 and grade["wrong_targets"]


def test_score_distinguishes_correct_reading_from_lost_requirement_in_plan():
    expected = cases()[0]["expected"]
    claims = [{"value": item["contains"][0], "quote": item["contains"][0], "turn": 0}
              for item in expected["requirements"]]
    reading = {"actions": [{"kind": {"value": "modify"},
                            "targets": [{"file": "reader.py", "value": "normalize",
                                         "quote": "reader.py 中的 normalize", "turn": 0}],
                            "references": [], "requirements": claims}], "constraints": []}
    task = {"workflow": "feature", "operation": "modify", "target_file": "reader.py",
            "action": "write", "requirements": [{**c, "target_symbol": "normalize"} for c in claims],
            "depends_on": [], "constraints": []}
    verification = {"workflow": "verification", "operation": "run", "target_file": "reader.py",
                    "action": "test", "depends_on": [0], "constraints": []}
    response = {"interpretation": {"reading": reading},
                "decision": {"kind": "goal", "spec": {"plan": {"tasks": [task, verification]}}}}
    assert score_requirements(expected, response)["errors"] == []
    damaged = deepcopy(response)
    damaged["decision"]["spec"]["plan"]["tasks"][0]["requirements"].pop()
    grade = score_requirements(expected, damaged)
    assert grade["reading"]["matched"] == 2 and grade["plan"]["matched"] == 1
    assert grade["errors"] == ["plan_requirements_missing"]
    damaged["decision"]["spec"]["plan"]["tasks"][1]["depends_on"] = []
    assert "wrong_dependencies" in score_requirements(expected, damaged)["errors"]


def test_named_nonfile_subject_does_not_claim_an_explicit_file():
    from evals.requirement_acceptance import _reading_claims
    reading = {"actions": [{
        "kind": {"value": "modify"}, "references": [],
        "targets": [{"value": "CSV 导出", "file": "", "quote": "CSV 导出", "turn": 0}],
        "requirements": [{"value": "不能多出一列", "quote": "不能多出一列"}],
    }]}
    assert _reading_claims(reading)[0]["file"] == ""
