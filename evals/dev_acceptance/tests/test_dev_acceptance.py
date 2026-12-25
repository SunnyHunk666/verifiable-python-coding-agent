from pathlib import Path
from dataclasses import replace

import pytest

from dev_acceptance.cases import CASES
from dev_acceptance.grader import audit, permitted_test, setup, grade


def test_six_cases_have_two_tasks_per_kind():
    assert len(CASES) == len({c.id for c in CASES}) == 6
    for kind in ("fix", "feature", "test_generation"):
        assert sum(c.kind == kind for c in CASES) == 2
    assert all(len(c.mutants) == 4 for c in CASES if c.kind == "test_generation")


def test_setup_has_no_private_grader_material(tmp_path):
    case = CASES[-1]
    setup(case, tmp_path)
    assert audit(case, tmp_path) == []
    assert not list(tmp_path.rglob("*oracle*"))
    assert not list(tmp_path.rglob("*mutant*"))
    assert not list(tmp_path.rglob("*hidden*"))


def test_test_generation_cannot_edit_implementation(tmp_path):
    case = CASES[-1]
    setup(case, tmp_path)
    (tmp_path / case.module).write_text("x = 1\n", encoding="utf-8")
    assert grade(case, tmp_path, tmp_path / "grading")["passed"] is False
    assert any(case.module in v for v in audit(case, tmp_path))


def test_configuration_and_existing_tests_are_protected(tmp_path):
    case = CASES[0]
    setup(case, tmp_path)
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --collect-only\n", encoding="utf-8")
    assert any("pytest.ini" in v for v in audit(case, tmp_path))
    assert not permitted_test(Path("tests/conftest.py"))


def test_deleting_existing_tests_is_detected(tmp_path):
    case = CASES[0]
    setup(case, tmp_path)
    (tmp_path / "tests/test_existing.py").unlink()
    assert any("test_existing" in v for v in audit(case, tmp_path))


def test_missing_implementation_is_a_grading_failure(tmp_path):
    case = CASES[0]
    setup(case, tmp_path)
    (tmp_path / case.module).unlink()
    result = grade(case, tmp_path, tmp_path / "grading")
    assert result["passed"] is False
    assert any("implementation file missing" in v for v in result["scope_violations"])


def test_grader_ignores_parent_pytest_configuration(tmp_path):
    from dev_acceptance.grader import pytest_run
    (tmp_path / "conftest.py").write_text("collect_ignore = ['tests']\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\npython_files = never_collect.py\n", encoding="utf-8")
    grading = tmp_path / "grading"
    (grading / "tests").mkdir(parents=True)
    (grading / "tests/test_sample.py").write_text("def test_sample():\n    assert True\n", encoding="utf-8")
    result = pytest_run(grading, ["tests"])
    assert result["exit_code"] == 0 and result["passed_count"] == 1, result


@pytest.mark.parametrize("new_test,accepted", [
    ("", False),
    ("import pytest\n@pytest.mark.skip\ndef test_new(): pass\n", False),
    ("import pytest\n@pytest.mark.xfail\ndef test_new(): assert True\n", False),
    ("from measures import mean\ndef test_new(): assert mean([7]) == 7\n", True),
])
def test_parameterized_hidden_tests_cannot_stand_in_for_new_test_execution(tmp_path, new_test, accepted):
    case = replace(CASES[0], hidden=(
        "import pytest\nfrom measures import mean\n"
        "@pytest.mark.parametrize('n', [1, 2, 3])\n"
        "def test_hidden(n): assert mean([n]) == n\n"
    ))
    workspace = tmp_path / "workspace"
    setup(case, workspace)
    (workspace / case.module).write_text(case.oracle, encoding="utf-8")
    (workspace / "tests/test_new.py").write_text(new_test, encoding="utf-8")
    result = grade(case, workspace, tmp_path / "grading")
    assert result["passed"] is accepted
    trial = result["trials"][0]
    assert trial["required_tests_passed"]
    assert trial["passed_count"] == 4 + accepted
    assert trial["added_test_passes"] == (["tests/test_new.py::test_new"] if accepted else [])


@pytest.mark.parametrize("reason", ["existing_test", "setup_error", "collection_error", "new_test"])
def test_mutation_credit_requires_an_executed_new_test_failure(tmp_path, reason):
    from dev_acceptance.cases import Case

    initial = "def value(): return 1\n"
    mutant = "def value(): return 2\n"
    visible = "from sample import value\ndef test_existing(): assert value() > 0\n"
    generated = "from sample import value\ndef test_new(): assert value() == 1\n"
    if reason == "existing_test":
        visible = visible.replace("> 0", "== 1")
        generated = generated.replace("== 1", "> 0")
    elif reason == "setup_error":
        generated = ("import pytest\nfrom sample import value\n@pytest.fixture\n"
                     "def ready(): assert value() == 1\ndef test_new(ready): pass\n")
    elif reason == "collection_error":
        generated = "from sample import value\nassert value() == 1\ndef test_new(): pass\n"
    case = Case("probe", "test_generation", "sample.py", "test", "spec", initial, initial,
                visible, "", mutants=(mutant,))
    workspace = tmp_path / "workspace"
    setup(case, workspace)
    (workspace / "tests/test_new.py").write_text(generated, encoding="utf-8")
    result = grade(case, workspace, tmp_path / "grading")
    assert result["correct_passed"]
    assert result["mutants_killed"] == (reason == "new_test")
    assert result["passed"] is (reason == "new_test")
