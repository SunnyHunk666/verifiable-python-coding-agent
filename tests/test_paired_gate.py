from types import SimpleNamespace

import pytest

from agent.contracts import contract_id, paired_test_rejection, requires_paired_tests
from agent.create_agent import _build_agent
from evals.dev_acceptance.repository_runtime import configure_repository_tools, repository_spec
from tools.verification.pytest_capture import ObservedResult
from tools.builtins.tool_def import ToolOutput
from tools.verification.implementation_evidence import record_paired_tests
from tools.verification.run_tests import VerifyLedger
from tools.verification.verification_cache import fingerprint, runtime_excludes
from tools.workspace_policy import WorkspacePolicy


IMAGE = "sha256:" + "a" * 64
TEST = "tests/test_feature.py"


def test_paired_contract_is_explicit(tmp_path):
    repo = {"kind": "feature", "variant": "candidate", "docker_image": IMAGE}
    policy = WorkspacePolicy("src", False, (), ("tests",))
    plain = repository_spec(tmp_path, "change code", policy, repo)
    paired = repository_spec(tmp_path, "change code", policy, {**repo, "require_regression_tests": True})
    assert not requires_paired_tests(plain) and requires_paired_tests(paired)
    assert contract_id(paired) != contract_id(plain)
    for override in ({"kind": "test_generation"}, {"docker_image": None}, {"require_regression_tests": "false"}):
        with pytest.raises(ValueError):
            repository_spec(tmp_path, "change code", policy, {**repo, "require_regression_tests": True, **override})


def test_evidence_is_historical_after_restore(tmp_path):
    goal = SimpleNamespace(spec=SimpleNamespace(workspace_root=tmp_path), generation=1)
    ledger = VerifyLedger()
    ledger.paired_tests = {"generation": 1, "revision": 0, "workspace": "hash", "verdict": "distinguishes_change"}
    ledger.workspace_evidence = (tmp_path, "hash", (), "1")
    assert paired_test_rejection(goal, ledger) is None
    saved = ledger.snapshot()
    ledger.restore(saved)
    assert "paired_tests" in saved and ledger.paired_tests is None
    assert paired_test_rejection(goal, ledger)


def test_model_sees_the_failing_node_and_location(tmp_path):
    goal = SimpleNamespace(spec=SimpleNamespace(workspace_root=tmp_path), generation=1)
    ledger = VerifyLedger()
    ledger.workspace_evidence = (tmp_path, "hash", (), "1")
    public = ToolOutput("Public checks passed", {"test_ok": True})
    node = TEST + "::test_feature"
    row = {"status": "call_failed", "failure_output": "expected error", "nodes": {
        node: {"failure_locations": {"call": {"file": TEST, "line": 7}}}}}
    def runner(expected, deadline):
        return {"verdict": "both_failed", "base": row, "submitted": row}
    result = record_paired_tests(public, goal, ledger, runner, None, False)
    assert f"{node} (call {TEST}:7)" in result and "both_failed" in result
    assert result.metadata["paired_tests"] == ledger.paired_tests
    failed = ToolOutput("Public checks failed", {"test_ok": False})
    assert record_paired_tests(failed, goal, ledger, None, None, False) is failed
    assert ledger.paired_tests is None


def test_isolated_inputs_and_restart(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    impl = root / "src/feature.py"
    impl.write_text("original", encoding="utf-8")
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    repo = {"kind": "feature", "variant": "candidate", "docker_image": IMAGE, "public_tests": [],
            "package_root": "src", "require_regression_tests": True}
    spec = repository_spec(root, "implement and add tests", WorkspacePolicy("src", False, (), ("tests",)), repo)
    rt = _build_agent(root, root)
    rt.goal.reset(spec.objective, spec)
    configure_repository_tools(rt, spec, repo, tmp_path)
    impl.write_text("submitted", encoding="utf-8")
    (root / "tests").mkdir()
    (root / TEST).write_text("generated", encoding="utf-8")
    (tmp_path / "private-oracle").touch()
    configure_repository_tools(rt, spec, repo, tmp_path)  # Do not rebase onto the edited workspace.
    seen = []

    def runner(ws, config, folder, *, failure_locations):
        assert failure_locations and not (ws / ".git").exists() and not (ws / "private-oracle").exists()
        assert (ws / TEST).read_text() == "generated"
        content = (ws / "src/feature.py").read_text()
        seen.append(content)
        failed = content == "original"
        row = {"file": TEST, "nodeid": TEST + "::test_feature", "failure_kind": "assertion", "phases": {
            s: {"outcome": "failed" if failed and s == "call" else "passed", "xfail": False}
            for s in ("setup", "call", "teardown")}}
        return lambda *args: ObservedResult(int(failed), "", {"items": [row], "collection_errors": []})

    monkeypatch.setattr("evals.dev_acceptance.paired_tests.public_validation_runner", runner)
    def inputs():
        return fingerprint(root, bounded=False, exclude=runtime_excludes(rt.context, rt.memory_manager))

    pair = rt.context["paired_test_runner"](inputs(), None)
    assert seen == ["original", "submitted"] and pair["verdict"] == "distinguishes_change"
    assert set(pair["artifacts"]) == {"src/feature.py", TEST}
    def racing_runner(ws, config, folder, **kwargs):
        impl.write_text("changed while testing", encoding="utf-8")
        return runner(ws, config, folder, **kwargs)

    monkeypatch.setattr("evals.dev_acceptance.paired_tests.public_validation_runner", racing_runner)
    assert rt.context["paired_test_runner"](inputs(), None)["verdict"] == "inputs_changed"
    impl.write_text("original", encoding="utf-8")
    assert rt.context["paired_test_runner"](inputs(), None)["verdict"] == "missing_artifacts"
    (root / "setup.cfg").touch()
    assert rt.context["paired_test_runner"](inputs(), None)["verdict"] == "outside_contract"
