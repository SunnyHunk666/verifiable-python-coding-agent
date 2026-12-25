from types import SimpleNamespace

import pytest

from evals.dev_acceptance.examples.sphinx_include import observation
from evals.local_bench import closeout_shadow as shadow
from evals.local_bench import repo_pilot


def classify_html(text):
    page = ("<html><head><title>REPLACED</title></head><body><script>REPLACED</script>"
            + text + "</body></html>")
    return shadow.classify({"code": 0, "module": "/workspace/sphinx/__init__.py", **observation(page)})


@pytest.mark.parametrize(("page", "expected"), [
    ("<p>Main begins REPLACED Main ends</p><p>Included begins &amp;REPLACE_ME; Included ends</p>", "reported_bug"),
    ("<div>Included begins <b>REPLACED</b> Included ends</div><p>Main begins REPLACED Main ends</p>", "expected_behavior"),
    ("<p>Main begins REPLACED Main ends</p><p>Main begins REPLACED Main ends</p>", "unexpected_output"),
    ("<p>Main begins &amp;REPLACE_ME; Main ends</p><p>Included begins REPLACED Included ends</p>", "unexpected_output"),
    ("<p>Main begins REPLACED Main ends</p>", "unexpected_output"),
])
def test_rendered_locations(page, expected):
    assert classify_html(page) == expected


@pytest.mark.parametrize("result", [
    None, {"module": "/usr/lib/sphinx/__init__.py", "code": 0},
    {"module": "/workspace/sphinx/__init__.py", "code": 1},
])
def test_invalid_build_is_inconclusive(result):
    status = shadow.classify(result)
    assert status == "unusable"
    assert shadow.shadow_decision("reported_bug", status) == "inconclusive"


@pytest.mark.parametrize(("base", "submitted", "expected"), [
    ("reported_bug", "expected_behavior", "would_allow"), ("reported_bug", "reported_bug", "would_hold"),
    ("expected_behavior", "reported_bug", "inconclusive"), ("reported_bug", "unusable", "inconclusive"),
    ("reported_bug", "unexpected_output", "inconclusive"),
])
def test_shadow_decision_requires_known_behavior(base, submitted, expected):
    assert shadow.shadow_decision(base, submitted) == expected


def test_stale_source_is_never_measured(tmp_path, monkeypatch):
    case = SimpleNamespace(instance_id=shadow.ISSUE, base_commit="commit")
    image = "sha256:" + "a" * 64
    root = tmp_path / "delivery"
    root.mkdir()
    (root / "changed.py").write_text("new content")
    monkeypatch.setattr(shadow, "fresh_workspace", lambda case, path, private: SimpleNamespace(repo_dir=path.parent))
    def unexpected_probe(*args):
        pytest.fail("stale verification reached the behavior probe")
    monkeypatch.setattr(shadow, "observe", unexpected_probe)
    agent = {"outcome": "done", "completion": {"outcome": "done", "artifacts": {"changed.py": "old digest"},
             "verification": {"current": True, "scope": "full", "revision": 2, "verified_revision": 2}}}
    assert shadow.inspect_closeout(case, root, image, agent, tmp_path)["reason"] == "delivery_manifest_mismatch"
    agent["completion"]["verification"]["verified_revision"] = 1
    assert shadow.inspect_closeout(case, root, image, agent, tmp_path)["reason"] == "missing_current_verification"
    agent["outcome"] = "timeout"
    assert shadow.inspect_closeout(case, root, image, agent, tmp_path)["decision"] == "not_applicable"


@pytest.mark.parametrize("enabled", [True, False])
def test_measure_records_shadow_after_closeout_without_changing_grade(tmp_path, monkeypatch, enabled):
    case = SimpleNamespace(instance_id=shadow.ISSUE, problem_statement="Example")
    root = tmp_path / "workspace"
    root.mkdir()
    ws = SimpleNamespace(repo_dir=root, package_root="")
    agent = {"outcome": "done"}
    events = []
    def worker(*args, **kwargs):
        events.append("worker")
        return agent, {}, 1
    def inspect(case, root, image, published, folder):
        assert published is agent
        events.append("shadow")
        return {"decision": "would_hold"}
    def grade(*args, **kwargs):
        events.append("grade")
        return {"passed": True}
    monkeypatch.setattr(repo_pilot, "fresh_workspace", lambda *args: ws)
    monkeypatch.setattr(repo_pilot, "venv_python", lambda case: tmp_path / "python")
    monkeypatch.setattr(repo_pilot, "run_worker", worker)
    monkeypatch.setattr(repo_pilot, "grade_changes", grade)
    monkeypatch.setattr(shadow, "inspect_closeout", inspect)
    row = repo_pilot.measure(case, tmp_path, 60, task=("fix", "sphinx", "tests", "tests/test_example.py"),
                             docker_image="sha256:" + "a" * 64, closeout_shadow=enabled)
    assert row["workflow_done"] and row["artifact_passed"]
    assert events == (["worker", "shadow", "grade"] if enabled else ["worker", "grade"])
    assert ("closeout_shadow" in row) == (tmp_path / "closeout_shadow.json").exists() == enabled
