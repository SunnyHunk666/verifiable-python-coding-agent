import json
import subprocess
from types import SimpleNamespace

import pytest

from agent.contracts import public_reproduction_profile, reproduction_rejection
from evals.dev_acceptance import public_reproduction as probe
from evals.dev_acceptance.repository_runtime import repository_spec
from tools.builtins.tool_def import ToolOutput
from tools.verification.reproduction_evidence import record_reproduction
from tools.verification.run_tests import VerifyLedger
from tools.workspace_policy import WorkspacePolicy


def test_contract_and_receipt_lifetime(tmp_path):
    repo = {"kind": "fix", "variant": "candidate", "docker_image": "sha256:" + "a" * 64}
    def make(config):
        return repository_spec(tmp_path, "fix collection", WorkspacePolicy("src", False, ()), config)

    assert public_reproduction_profile(make(repo)) is None
    repo["public_reproduction"] = probe.DECORATOR_PROFILE
    goal = SimpleNamespace(spec=make(repo), generation=42)
    for change in ({"kind": "feature"}, {"public_reproduction": "unknown"}, {"docker_image": None}):
        with pytest.raises(ValueError):
            make({**repo, **change})
    ledger = VerifyLedger()
    ledger.workspace_evidence = (tmp_path, "digest", (), "42")
    suite = ToolOutput("suite passed", {"test_ok": True})

    def runner(expected, deadline, force):
        assert expected == "digest"
        return {"verdict": "resolved", "base": {"status": "reported_bug"}, "current": {"status": "expected_behavior"}}

    run = record_reproduction(suite, goal, ledger, runner, None, False)
    assert not run.metadata["reproduction_reused"] and reproduction_rejection(goal, ledger) is None
    assert record_reproduction(suite, goal, ledger, None, None, False).metadata["reproduction_reused"]
    goal.generation += 1
    assert reproduction_rejection(goal, ledger)
    goal.generation -= 1
    ledger.public_reproduction["current"] = {"status": "unexpected_behavior"}
    assert reproduction_rejection(goal, ledger)
    assert not record_reproduction(suite, goal, ledger, runner, None, True).metadata["reproduction_reused"]
    state = ledger.snapshot()
    ledger.restore(state)
    assert state["public_reproduction"]["verdict"] == "resolved" and reproduction_rejection(goal, ledger)
    ledger.workspace_evidence = (tmp_path, "digest", (), "42")
    unavailable = record_reproduction(suite, goal, ledger, None, None, True)
    assert unavailable.metadata["public_reproduction"]["verdict"] == "runner_unavailable"
    assert reproduction_rejection(goal, ledger)

    def race(*args):
        ledger._mark_dirty()
        return runner(*args)

    changed = record_reproduction(suite, goal, ledger, race, None, True)
    assert changed.metadata["public_reproduction"]["verdict"] == "inputs_changed"
    assert ledger.public_reproduction is None


@pytest.mark.parametrize("exit_code,internal,node,line,message,status", [
    (3, [["IndexError", "list index out of range"]], None, 0, "", "reported_bug"),
    (3, [["RuntimeError", "unrelated"]], None, 0, "", "unexpected_behavior"),
    (2, [], "test_example.py", 1, "NameError: undefined identifier deco", "expected_behavior"),
    (2, [], "test_example.py", 1, "NameError: no such name 'other'", "unexpected_behavior"),
    (2, [], "test_example.py", 2, "NameError: undefined identifier deco", "unexpected_behavior"),
    (2, [], "conftest.py", 1, "NameError: undefined identifier deco", "unexpected_behavior"),
    (0, [], None, 0, "", "unexpected_behavior"),
    (137, [], None, 0, "", "timeout"),
])
def test_only_expected_collection_failure_passes(tmp_path, monkeypatch, exit_code, internal, node, line, message, status):
    reports = [{"node": node, "file": node, "line": line, "message": message}] if node else []
    observed = {"code": exit_code, "internal": internal, "collection": reports, "module": "/workspace/src/pytest/__init__.py"}
    monkeypatch.setattr(probe, "command", lambda *a, **kw: [])
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], exit_code,
                        stdout=probe.MARKER + json.dumps(observed), stderr=""))
    repo = {"docker_image": "image", "package_root": "src"}
    assert probe.observe(tmp_path, repo, probe.DECORATOR_PROFILE, None)["status"] == status


def test_timeout_or_output_without_observer_cannot_complete(tmp_path, monkeypatch):
    repo = {"docker_image": "image", "package_root": "src"}
    monkeypatch.setattr(probe, "command", lambda *a, **kw: [])
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 2, "NameError: deco", ""))
    assert probe.observe(tmp_path, repo, probe.DECORATOR_PROFILE, None)["status"] == "unusable_execution"

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired([], 35)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert probe.observe(tmp_path, repo, probe.DECORATOR_PROFILE, None)["status"] == "timeout"


def test_cleanup_must_run_and_surface_its_own_error():
    from evals.dev_acceptance.public_examples import CLEANUP, classify

    node = "test_example.py::MyTest::test_one"
    data = dict(code=0, collected=[node], events=["body", "cleanup"], failures=[], calls=[[node, "passed"]])
    assert classify(CLEANUP, data) == "cleanup_error_unreported"
    assert classify(CLEANUP, {**data, "code": 1, "failures": [[node, "teardown", "TypeError"]]}) == "unexpected_behavior"


def test_child_route_requires_matching_body_and_working_parent():
    from evals.dev_acceptance.public_examples import SUBDOMAIN, classify

    for routes in ([[200, "index"], [404, ""], [404, ""]], [[200, "index"], [200, "parent"], [200, "index"]]):
        assert classify(SUBDOMAIN, {"code": 0, "routes": routes}) == "unexpected_behavior"


def test_stepwise_needs_the_first_two_real_failures_and_three_collected():
    from evals.dev_acceptance.public_examples import STEPWISE, classify

    nodes = ["test_example.py::test_" + name for name in ("one", "two", "three")]
    data = dict(code=2, collected=nodes, calls=[[n, "failed"] for n in nodes[:2]],
                failures=[[n, "call", "AssertionError"] for n in nodes[:2]])
    assert classify(STEPWISE, data) == "expected_behavior"
    assert classify(STEPWISE, {**data, "collected": nodes[:2]}) == "unexpected_behavior"
    assert classify(STEPWISE, {**data, "calls": data["calls"][:1]}) == "unexpected_behavior"


def test_collection_requires_the_real_plugin_item_to_run():
    from evals.dev_acceptance.delivery_examples import classify_black

    node = "test_something.py::BLACK"
    data = dict(code=0, items=[[node, "pytest_black", "BlackItem"]], calls=[[node, "passed"]], collection_errors=[])
    assert classify_black(data) == "expected_behavior"
    assert classify_black({**data, "calls": []}) == "unexpected_behavior"
    assert classify_black({**data, "items": [[node, "fake_plugin", "BlackItem"]]}) == "unexpected_behavior"


def test_retention_checks_both_payloads_and_rotates_the_oldest_session():
    from evals.dev_acceptance.delivery_examples import classify_retention

    sessions = []
    for i, policy in enumerate(["default"] * 4 + ["failed", "all", "none"]):
        sessions.append(dict(policy=policy, code=1, intended_failure=True, summary=["1 failed, 1 passed"],
                             paths={"failed": "a", "passed": "b"},
                             retained={"failed": policy != "none", "passed": policy == "all"},
                             retained_sessions=list(range(max(1, i - 1), i + 2))))
    assert classify_retention({"sessions": sessions}) == "expected_behavior"
    for row in sessions[:4]:
        row["retained"]["passed"] = True
    assert classify_retention({"sessions": sessions}) == "explicit_policies_pass_default_retains_all"
    sessions[3]["retained_sessions"] = [1, 2, 3]
    assert classify_retention({"sessions": sessions}) == "unexpected_behavior"


def test_retention_gate_is_bound_to_an_isolated_feature(tmp_path):
    from evals.dev_acceptance.delivery_examples import RETENTION

    repo = dict(kind="feature", variant="candidate", docker_image="sha256:" + "a" * 64, public_reproduction=RETENTION)
    policy = WorkspacePolicy("src", False, ())
    assert public_reproduction_profile(repository_spec(tmp_path, "retain directories", policy, repo)) == RETENTION
    with pytest.raises(ValueError):
        repository_spec(tmp_path, "retain directories", policy, {**repo, "kind": "fix"})
