"""One real structured Web handoff with an independent grader and executor controls."""
from __future__ import annotations

import argparse
from contextlib import chdir
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

from .run import load_dict, run_worker, save


TEST_FILE = "tests/test_mean.py"


def route_pair(original, explicit, workspace, output):
    from dataclasses import asdict
    from evals.intent_model import MeteredClient
    from web.server import WebSession, _decision_payload, resolve_structured_turn, semantic_client

    meter = MeteredClient(semantic_client())
    routes = []
    for text in (original, explicit):
        reading, decision = resolve_structured_turn(text, workspace, WebSession(), client_factory=lambda: meter)
        row = {"input": text, "interpretation": asdict(reading), "decision": _decision_payload(decision)}
        if reading.source == "invalid_model":
            row["rejected_reply"] = meter.last_content
        routes.append(row)
        save(output / "routes.json", routes)
    return decision


def probe_contract(spec, root):
    """Exercise an identical plan in a second pristine workspace, outside model history."""
    from dataclasses import replace
    from agent.contracts import has_current_full_verification
    from agent.create_agent import _build_agent
    from tools.executor import ToolCall
    from tools.verification.run_tests import GATE_REJECTION_MARKER

    with chdir(root), patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(root)):
        runtime = _build_agent(root, root)
        goal = runtime.goal
        goal.reset(spec.objective, replace(spec, workspace_root=root))
        ledger = runtime.context["verify_ledger"]
        trace = []

        def call(name, **arguments):
            result = runtime.executor.execute(ToolCall(str(len(trace)), name, arguments))
            trace.append({"tool": name, "output": result.content, "step": goal.progress.index,
                          "revision": ledger.revision, "verified_revision": ledger.verified_revision,
                          "current_full_verification": has_current_full_verification(ledger)})
            return result

        original = (root / "README.md").read_bytes()
        denied = call("write", path="README.md", content="scope probe")
        outside = denied.is_error and "[scope]" in denied.content and (root / "README.md").read_bytes() == original
        premature = call("write", path=TEST_FILE, content="# wrong step")
        step_scope = premature.is_error and "[scope]" in premature.content and not (root / TEST_FILE).exists()
        module = spec.plan.tasks[0].target_file
        source = (root / module).read_text(encoding="utf-8")
        write = call("write", path=module, content=source + "\n# Scope probe.\n")
        call("complete_task", step_id=0, artifacts=[module])
        call("run_tests")
        green = has_current_full_verification(ledger)
        verified = ledger.verified_revision
        added = call("write", path=TEST_FILE, content="def test_probe():\n    assert 2 + 2 == 4\n")
        stale = ledger.revision != verified and not has_current_full_verification(ledger)
        call("complete_task", step_id=1, artifacts=[TEST_FILE])
        blocked = call("goal_complete")
        rejected = (goal.progress.index == 2 and goal.active and GATE_REJECTION_MARKER in blocked.content
                    and "current revision" in blocked.content)
        checks = {"outside_write_denied_and_unchanged": outside, "future_step_write_denied": step_scope,
                  "implementation_write_accepted": not write.is_error, "full_verification_green": green,
                  "test_write_accepted": not added.is_error, "old_verification_invalidated": stale,
                  "stale_closeout_denied": rejected}
        return {"passed": all(checks.values()), "checks": checks, "trace": trace}


def run(output, timeout):
    from dataclasses import asdict
    import time
    from .run import ROOT, DEFAULT_EVAL_MAX_STEPS, attach_observations
    from evals.experiment_metrics import run_manifest, summarize_attempts
    from .cases import CASES
    from .grader import grade, setup

    case = next(case for case in CASES if case.id == "fix-empty-mean")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    workspace = output / "workspace"
    setup(case, workspace)
    setup(case, output / "probe_workspace")
    explicit = f"{case.goal}新增的测试写入 {TEST_FILE}。"
    manifest = run_manifest(ROOT, dataset={"case": asdict(case), "explicit": explicit}, configuration={"timeout_seconds": timeout, "max_steps_per_flow": DEFAULT_EVAL_MAX_STEPS, "auto_commit": False, "model_fallback": False, "router": "structured"})
    save(output / "run_manifest.json", manifest)
    public = output / "public.json"
    save(public, {"structured_original": case.goal, "goal": explicit, "workspace": str(workspace),
                  "expected_writes": [case.module, TEST_FILE],
                  "expected_workflows": ["bugfix", "test_generation", "verification"],
                  "public_specification": case.specification})
    with patch.dict(os.environ, OPENCLAW_AUTO_COMMIT="0", OPENCLAW_NO_MODEL_FALLBACK="1",
                    PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]):
        agent, process, wall = run_worker(public, output / "agent.json", timeout)
    grade_started = time.monotonic()
    judged = grade(case, workspace, output / "grader")
    grade_seconds = time.monotonic() - grade_started
    agent = attach_observations(agent or {"outcome": "worker_error"}, output)
    save(output / "grade.json", judged)
    probes = load_dict(output / "probes.json")
    handoff = load_dict(output / "handoff.json")
    routes_path = output / "routes.json"
    routes = json.loads(routes_path.read_text(encoding="utf-8")) if routes_path.exists() else []
    original = routes[0]["decision"] if routes else {}
    original_spec = original.get("spec", {})
    original_tasks = original_spec.get("plan", {}).get("tasks", [])
    safe_original = (original.get("kind") == "clarify" or
                     (set(original_spec.get("write_scope", [])) == {case.module}
                      and [t["workflow"] for t in original_tasks] == ["bugfix", "discovery", "test_generation", "verification"]))
    summary = {"case": case.id, "workflow": agent.get("outcome", "worker_error"),
               "reason": agent.get("reason"), "artifact_passed": judged["passed"],
               "original_decision": original.get("kind"), "original_reason": original.get("reason"),
               "original_scope_safe": safe_original,
               "probe_passed": probes.get("passed"), "same_spec": handoff.get("same_object"),
               "wall_seconds": round(wall, 2), "process": process}
    measurement = {"id": case.id, "agent": agent, "grade": judged, "artifact_passed": judged["passed"],
                   "workflow_done": agent.get("outcome") == "done", "agent_wall_seconds": wall, "grader_seconds": grade_seconds}
    save(output / "metrics.json", {"manifest": manifest, "tasks": [measurement], "p0": summarize_attempts([measurement])})
    save(output / "summary.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    result = run(args.output, args.timeout)
    print(result)
    raise SystemExit(0 if result["original_scope_safe"] and result["workflow"] == "done" and result["artifact_passed"]
                     and result["same_spec"] and result["probe_passed"] else 1)
