import sys
from types import SimpleNamespace

from agent.verification.completion_summary import completion_report
from evals.dev_acceptance.repository_runtime import public_validation_runner
from tools.verification.run_tests import VerifyLedger, make_run_tests_tool


def test_observations_follow_workspace_and_actual_public_node_selection(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    extra = "test_new.py"
    public = "test_public.py"
    (root / public).write_text("def test_a(): pass\ndef test_b(): assert False\n", encoding="utf-8")
    (root / extra).write_text(
        "import pytest\ndef test_ok(): pass\n"
        "@pytest.mark.skip\ndef test_skip(): assert False\n"
        "@pytest.mark.xfail\ndef test_xfail(): assert False\n", encoding="utf-8")
    repo = {"public_tests": [public], "public_nodes": [public + "::test_a"],
            "python": sys.executable, "package_root": "."}
    runner = public_validation_runner(root, repo, tmp_path)
    ledger = VerifyLedger()
    run = make_run_tests_tool(root, ledger, default_paths=(public,), run_command=runner,
                              reuse=True, bind_workspace=True).execute
    spec = SimpleNamespace(workspace_root=root, acceptance="tests", plan=None)
    # Track a generated test even if it was omitted from a step receipt.
    progress = SimpleNamespace(receipts={}, artifact_baselines={extra: None},
                               completed=[], plan=SimpleNamespace(tasks=[]))
    goal = SimpleNamespace(spec=spec, progress=progress, outcome="done")

    def summary():
        return completion_report(goal, ledger)["verification"]

    assert summary()["test_files"][extra]["status"] == "no_node_evidence"
    assert run(paths=extra).metadata["test_ok"]
    assert run().metadata["test_ok"]
    assert run(paths=extra).metadata["verification_reused"]
    report = summary()
    assert [r["scope"] for r in report["runs"]] == ["targeted", "full"]
    cmd = report["runs"][1]["commands"][-1]
    assert [i["nodeid"] for i in cmd["pytest"]["items"]] == [public + "::test_a"]
    assert report["test_files"][extra]["nodes"] == {
        extra + "::test_ok": ["passed"], extra + "::test_skip": ["skipped"], extra + "::test_xfail": ["xfailed"]}

    (root / extra).write_text("def test_now_red(): assert False\n", encoding="utf-8")
    assert run().metadata["test_ok"]
    assert len(summary()["runs"]) == 1
    assert summary()["test_files"][extra]["status"] == "not_in_observed_nodes"
    assert not run(paths=extra).metadata["test_ok"]
    assert summary()["test_files"][extra]["nodes"] == {extra + "::test_now_red": ["failed"]}
    ledger.note_mutation("write", {})
    assert summary()["runs"] == []


def test_cache_returns_latest_forced_execution(tmp_path):
    target = "test_public.py"
    (tmp_path / target).write_text("def test_ok(): pass\n", encoding="utf-8")
    counts = iter((1, 2))

    def runner(command, cwd, timeout):
        return (0, f"{next(counts)} passed in 0.1s") if "-m pytest" in command else (0, "")

    ledger = VerifyLedger()
    run = make_run_tests_tool(tmp_path, ledger, run_command=runner, reuse=True).execute
    run(paths=target)
    run(paths=target, force=True)
    latest = run(paths=target).metadata
    assert latest["verification_reused"] and len(ledger.current_runs) == 1
    assert latest["verification"]["commands"][-1]["counts"] == {"passed": 2}
