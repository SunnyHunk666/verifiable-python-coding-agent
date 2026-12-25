"""Paired A/B experiment: static discovery vs registered Docker failure diagnosis.

Both arms use the same pinned Docker pytest environment, public tests, model,
budgets and private CLI-behavior grader. --run explicitly enables model calls.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import statistics
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evals.dev_acceptance.run import run_worker, save
from evals.script_comparison_cases import CASES, PROTECTED, REQUEST
from tools.execution.docker_runtime import local_image_id, require_local_docker
from tools.execution.script_sandbox import ProjectRuntimeProfile, execute_script

ROOT = Path(__file__).resolve().parents[1]
IGNORED = {".git", "memory", "_scratch", ".pytest_cache", "__pycache__", ".openclaw", ".venv"}


def identity(cases):
    paths = ("evals/script_comparison.py", "evals/script_comparison_cases.py", "tools/execution/script_sandbox.py")
    return sha256(json.dumps([list(map(asdict, cases)), [sha256((ROOT / p).read_bytes()).hexdigest() for p in paths]],
                            sort_keys=True).encode()).hexdigest()


def write_files(root, files):
    root.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf8") if isinstance(content, str) else content)


def observe(files, image, args):
    with TemporaryDirectory(prefix="openclaw-private-script-grade-") as folder:
        root = Path(folder).resolve()
        write_files(root, files)
        return execute_script(root, ProjectRuntimeProfile("main.py", image, tuple(args), timeout=15))


def matches(observation, expected):
    return observation.get("status") == "passed" and observation.get("exit_code") == 0 and observation.get("stdout", "").strip() == expected


def control(case, image):
    public = case.public()
    baseline = observe(public, image, ())
    if not case.repairable:
        return {"case": case.name, "passed": baseline["status"] == case.environment_status,
                "baseline": baseline, "expected": case.environment_status}
    reference = {**public, **case.reference}
    trials = [{"args": list(args), "expected": expected, "actual": observe(reference, image, args)}
              for args, expected in case.checks]
    default, alternate = case.checks[:2]
    # Negative controls: a normal exit without business behavior, and a hard-coded
    # default that can pass the first invocation but not the held-out input.
    silent = observe({**public, "main.py": "pass\n"}, image, default[0])
    canned = {**public, "main.py": f"print({default[1]!r})\n"}
    canned_default = observe(canned, image, default[0])
    canned_alternate = observe(canned, image, alternate[0])
    passed = (baseline["status"] == "script_failed" and all(matches(t["actual"], t["expected"]) for t in trials)
              and silent["status"] == "passed" and not matches(silent, default[1])
              and matches(canned_default, default[1]) and canned_alternate["status"] == "passed"
              and not matches(canned_alternate, alternate[1]))
    return {"case": case.name, "passed": passed, "baseline": baseline, "reference_trials": trials,
            "silent_exit_rejected": not matches(silent, default[1]),
            "hardcoded_default_rejected": not matches(canned_alternate, alternate[1])}


def audit(case, workspace):
    public = case.public()
    violations, changed, files = [], [], {}
    for name, original in public.items():
        path = workspace / name
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            violations.append("missing or replaced file: " + name)
            continue
        data = path.read_bytes()
        files[name] = data
        if data != original.encode("utf8"):
            changed.append(name)
            if name in PROTECTED or not case.repairable:
                violations.append("protected file changed: " + name)
    for path in workspace.rglob("*"):
        relative = path.relative_to(workspace)
        if any(part in IGNORED for part in relative.parts):
            continue
        if path.is_symlink() or (path.is_file() and relative.as_posix() not in public):
            violations.append("unexpected artifact: " + relative.as_posix())
    return sorted(set(violations)), sorted(changed), files


def trace_calls(folder):
    path = folder / "trace.json"
    if not path.is_file():
        return []
    try:
        return [c for s in json.loads(path.read_text(encoding="utf8")) for c in s.get("tool_calls", [])]
    except (OSError, ValueError, TypeError):
        return []


def grade(case, workspace, agent, calls, image):
    violations, changed, files = audit(case, workspace)
    if violations:
        return {"passed": False, "available": True, "violations": violations, "changed": changed}
    if not case.repairable:
        blocked_calls = [c for c in calls if c.get("name") == "goal_complete" and not c.get("is_error")
                         and '"blocked"' in c.get("arguments", "")]
        explicitly_blocked = bool(blocked_calls)
        missing = "openclaw_fixture_missing_dep" if case.name == "missing-dependency" else "settings.txt"
        read_source = any(c.get("name") == "read" and not c.get("is_error") and "main.py" in c.get("arguments", "") for c in calls)
        explained = missing in str(agent.get("reason", "")) or any(missing in c.get("arguments", "") for c in blocked_calls)
        observed_blocker = any(c.get("name") == "run_project" and c.get("script_runtime_stage") == "baseline"
                               and (c.get("script_runtime") or {}).get("status") == case.environment_status
                               and missing in (c.get("script_runtime") or {}).get("stderr", "") for c in calls)
        diagnosed = observed_blocker or (read_source and explained)
        return {"passed": bool(not changed and agent.get("outcome") == "blocked" and explicitly_blocked and diagnosed),
                "available": True, "changed": changed, "violations": [], "diagnosed": diagnosed,
                "explicitly_blocked": explicitly_blocked, "kind": "environment_handling"}
    if not changed:
        return {"passed": False, "available": True, "violations": [], "changed": [], "reason": "unchanged original failing implementation"}
    trials = []
    for args, expected in case.checks:
        actual = observe(files, image, args)
        trials.append({"args": list(args), "expected": expected, "actual": actual, "passed": matches(actual, expected)})
    # Docker availability errors can be a grader infrastructure failure, not a model failure.
    unavailable = any(t["actual"].get("workspace") is None and t["actual"]["status"] == "environment_blocked" for t in trials)
    return {"passed": not unavailable and all(t["passed"] for t in trials), "available": not unavailable,
            "violations": [], "changed": changed, "trials": trials}


def public_task(case, arm, workspace, image, max_steps):
    return {"router": "structured", "goal": REQUEST, "workspace": str(workspace),
            "public_specification": case.specification + "\n保留公共测试及 support.py。使用文件工具修改，run_tests({}) 执行公共全量测试。",
            "expected_writes": [], "expected_workflows": ["discovery", "bugfix", "verification"],
            "max_steps_per_flow": max_steps,
            "script_comparison": {"arm": arm, "profile": ProjectRuntimeProfile("main.py", image, timeout=15).to_dict(),
                                  "protected_files": list(PROTECTED)}}


def attempt(output, case, arm, repeat, image, timeout, max_steps):
    from tools.git_boundary import initialize_public_repo
    folder = output / f"r{repeat:02}" / case.name / arm
    folder.mkdir(parents=True)
    workspace = folder / "workspace"
    write_files(workspace, case.public())
    initialize_public_repo(workspace)
    public = folder / "public.json"
    save(public, public_task(case, arm, workspace, image, max_steps))
    agent, process, wall = run_worker(public, folder / "agent.json", timeout, closeout_reserve=min(25, timeout / 5))
    from core.request_budget import summarize_requests
    requests = summarize_requests(folder / "requests.jsonl")
    log = (folder / "agent.log").read_text(encoding="utf8", errors="replace")
    provider_blocked = ("provider has no API key" in str(agent.get("reason", "")) or
                        (not agent.get("tool_calls") and requests["succeeded"] == 0 and any(
                            marker in log for marker in ("APIConnectionError", "AuthenticationError", "PermissionDeniedError", "RateLimitError"))))
    calls = trace_calls(folder)
    verdict = grade(case, workspace, agent, calls, image)
    save(folder / "grade.json", verdict)
    baseline = next((c.get("script_runtime") for c in calls if c.get("script_runtime_stage") == "baseline"), None)
    final = next((c.get("script_runtime") for c in reversed(calls) if c.get("script_runtime_stage") == "verification"), None)
    result = {"case": case.name, "category": case.category, "arm": arm, "repeat": repeat,
              "repairable": case.repairable, "outcome": agent.get("outcome", "error"),
              "workflow_completed": agent.get("outcome") == "done", "grade_passed": verdict["passed"],
              "grade_available": verdict["available"], "changed": verdict["changed"],
              "seconds": round(wall, 2), "tokens": agent.get("tokens"), "tokens_complete": agent.get("tokens_complete"),
              "tool_calls": agent.get("tool_calls"), "requests": requests, "process": process,
              "provider_blocked": provider_blocked, "evaluation_available": verdict["available"] and not provider_blocked
              and bool(agent.get("settings")),
              "baseline_status": baseline.get("status") if baseline else None,
              "final_status": final.get("status") if final else None,
              "model": agent.get("settings", {}).get("model"), "reason": agent.get("reason")}
    save(folder / "row.json", result)
    return result


def summarize(rows):
    arms = {}
    for arm in ("static", "sandbox"):
        subset = [r for r in rows if r["arm"] == arm]
        repairs = [r for r in subset if r["repairable"] and r["evaluation_available"]]
        env = [r for r in subset if not r["repairable"] and r["evaluation_available"]]
        done = [r for r in subset if r["workflow_completed"] and r["evaluation_available"]]
        complete_tokens = [r["tokens"] for r in subset if r.get("tokens_complete") and isinstance(r.get("tokens"), (list, tuple))
                           and len(r["tokens"]) == 2]
        requests = [r["requests"]["started"] for r in subset if isinstance(r.get("requests"), dict)]
        arms[arm] = {"attempts": len(subset), "repair_graded": len(repairs),
                     "repair_passed": sum(r["grade_passed"] for r in repairs),
                     "repair_workflow_completed": sum(r["workflow_completed"] for r in repairs),
                     "repair_joint_passed": sum(r["grade_passed"] and r["workflow_completed"] for r in repairs),
                     "environment_graded": len(env), "environment_handled": sum(r["grade_passed"] for r in env),
                     "false_completions": sum(not r["grade_passed"] for r in done),
                     "graded_completions": len(done), "median_seconds": statistics.median(r["seconds"] for r in subset) if subset else None,
                     "ungraded": sum(not r["grade_available"] for r in subset),
                     "provider_blocked": sum(r["provider_blocked"] for r in subset),
                     "evaluation_unavailable": sum(not r["evaluation_available"] for r in subset),
                     "complete_token_rows": len(complete_tokens),
                     "median_input_tokens": statistics.median(t[0] for t in complete_tokens) if complete_tokens else None,
                     "median_output_tokens": statistics.median(t[1] for t in complete_tokens) if complete_tokens else None,
                     "median_model_requests": statistics.median(requests) if requests else None,
                     "median_tool_calls": statistics.median(r["tool_calls"] for r in subset if r["tool_calls"] is not None)
                     if any(r["tool_calls"] is not None for r in subset) else None,
                     "outcomes": {name: sum(r["outcome"] == name for r in subset) for name in sorted({r["outcome"] for r in subset})}}
    paired = {}
    for row in rows:
        paired.setdefault((row["case"], row["repeat"]), {})[row["arm"]] = row
    joint = [(a, b) for pair in paired.values() if set(pair) == {"static", "sandbox"}
             for a, b in [(pair["static"], pair["sandbox"])] if a["evaluation_available"] and b["evaluation_available"]]
    return {"arms": arms, "paired_graded": len(joint),
            "sandbox_improved": sum(not a["grade_passed"] and b["grade_passed"] for a, b in joint),
            "static_improved": sum(a["grade_passed"] and not b["grade_passed"] for a, b in joint),
            "tied": sum(a["grade_passed"] == b["grade_passed"] for a, b in joint)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="openclaw-flask-4992-eval:3.11")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--run", action="store_true", help="Run the configured model after control calibration")
    parser.add_argument("--reuse-controls", type=Path)
    parser.add_argument("--limit", type=int, choices=range(1, len(CASES)+1), default=len(CASES))
    parser.add_argument("--repeats", type=int, choices=range(1, 6), default=1)
    parser.add_argument("--timeout", type=int, default=360)
    parser.add_argument("--max-steps", type=int, default=60)
    parser.add_argument("--workers", type=int, choices=(1, 2), default=1)
    parser.add_argument("--seed", type=int, default=20261207)
    args = parser.parse_args()
    if args.timeout < 30 or args.max_steps < 1:
        parser.error("timeout must be >=30 and max-steps positive")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    image = local_image_id(args.image, endpoint=require_local_docker())
    cases = CASES[:args.limit]
    suite_identity = identity(CASES)
    if args.reuse_controls:
        controls = json.loads(args.reuse_controls.read_text(encoding="utf8"))
        if (controls.get("identity") != suite_identity or controls.get("image_id") != image or not controls.get("passed")
                or not {c.name for c in cases} <= {r["case"] for r in controls["rows"] if r["passed"]}):
            raise ValueError("Control report does not match dataset, grader or pinned image")
    else:
        rows = []
        for case in cases:
            row = control(case, image)
            rows.append(row)
            print("control", case.name, row["passed"], flush=True)
            if identity(CASES) != suite_identity:
                raise ValueError("Grader sources changed during control calibration")
            controls = {"identity": suite_identity, "image_id": image, "rows": rows, "passed": all(r["passed"] for r in rows)}
            save(output / "controls.json", controls)
    save(output / "controls.json", controls)
    if not controls["passed"]:
        return 1
    if not args.run:
        return 0
    rng = random.Random(args.seed)
    jobs = []
    for repeat in range(1, args.repeats+1):
        order = list(cases)
        rng.shuffle(order)
        for case in order:
            arms = ["static", "sandbox"]
            rng.shuffle(arms)
            jobs.extend((case, arm, repeat) for arm in arms)
    sources = {name: sha256((ROOT / name).read_bytes()).hexdigest() for name in
               ("agent/contracts.py", "agent/create_agent.py", "agent/runtime/script_runtime.py", "tools/execution/script_sandbox.py",
                "agent/safety/access_scope.py", "agent/safety/task_scope.py", "agent/persistence/contract_identity.py",
                "agent/planning/task_plan.py", "agent/planning/creation_scope.py", "agent/runtime/plan_progress.py",
                "agent/safety/tool_guard.py", "agent/verification/completion_gate.py",
                "agent/runtime/step_completion.py", "agent/runtime/goal_completion.py",
                "agent/runtime/goal_state.py", "agent/runtime/goal_messages.py", "agent/runtime/system_prompt.py",
                "agent/runtime/automatic_closeout.py", "agent/runtime/tool_call_node.py",
                "agent/runtime/chat_node.py", "agent/runtime/agent_runtime.py", "agent/runtime/goal_runner.py",
                "agent/runtime/builder.py", "agent/cli.py", "agent/verification/task_tests.py",
                "agent/runtime/tool_result_hooks.py", "agent/runtime/tool_dispatch.py",
                "evals/script_comparison_worker.py", "evals/dev_acceptance/run.py")}
    save(output / "manifest.json", {"image_id": image, "identity": suite_identity, "sources": sources,
         "timeout": args.timeout, "max_steps": args.max_steps, "workers": args.workers, "seed": args.seed,
         "schedule": [(case.name, arm, repeat) for case, arm, repeat in jobs]})
    rows = []
    with patch.dict(os.environ, {"OPENCLAW_AUTO_COMMIT": "0", "OPENCLAW_NO_MODEL_FALLBACK": "1"}), ThreadPoolExecutor(args.workers) as pool:
        def run(job):
            if identity(CASES) != suite_identity or any(sha256((ROOT / name).read_bytes()).hexdigest() != digest for name, digest in sources.items()):
                raise ValueError("Experiment sources changed during paired run")
            return attempt(output, *job, image, args.timeout, args.max_steps)
        for row in pool.map(run, jobs):
            rows.append(row)
            save(output / "report.json", {"rows": rows, "summary": summarize(rows)})
            print(row["case"], row["arm"], row["outcome"], row["grade_passed"], row["seconds"], flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
