"""Six interleaved reviews of a historical unsuccessful pytest fix."""
import argparse
import difflib
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import subprocess

from core.request_budget import summarize_requests
from evals.dev_acceptance.delivery_examples import BLACK
from evals.dev_acceptance.public_reproduction import DECORATOR_PROFILE, observe
from evals.dev_acceptance.run import ROOT, load_dict, run_worker, save
from evals.local_bench.implementation_review_ab import preflight, seed_signature
from evals.local_bench.regression_repair import grade
from evals.local_bench.replay_implementation_evidence import ARCHIVE
from evals.local_bench.repo_pilot import fresh_workspace, load_candidates, manifest
from evals.local_bench.review_failed_regressions import read
from tools.git_boundary import clean_git_env
from tools.workspace_policy import WorkspacePolicy


ISSUE = "pytest-dev__pytest-7749"
CASES = {ISSUE: ("src/_pytest/_code/source.py", DECORATOR_PROFILE),
         "pytest-dev__pytest-9279": ("src/_pytest/nodes.py", BLACK)}


def setup(case, folder, enabled, *, compare_hint=False):
    draft, profile = CASES[case.instance_id]
    archive = ARCHIVE / case.instance_id
    data = read(archive / "public.json")
    raw = (archive / "agent_workspace" / draft).read_bytes()
    artifacts = read(archive / "agent.json")["completion"]["artifacts"]
    if {k.replace("\\", "/"): v for k, v in artifacts.items()} != {draft: hashlib.sha256(raw).hexdigest()}:
        raise ValueError("Historical draft does not match the recorded delivery")
    if enabled or compare_hint:
        data["repository_workflow"]["public_reproduction"] = profile
    if compare_hint:
        data["repository_workflow"]["show_submission_hint"] = enabled
    ws = fresh_workspace(case, folder / "workspace", archive / "grader")
    data.update(workspace=str(ws.repo_dir), max_steps_per_flow=48, reproduction_review_seed={draft: raw.decode()})
    save(folder / "public.json", data)
    return data, ws, WorkspacePolicy.from_dict(data["file_policy"])


def actions(folder):
    result = []
    for step in read(folder / "trace.json") if (folder / "trace.json").exists() else []:
        batch = []
        for call in step["tool_calls"]:
            try:
                args = json.loads(call["arguments"])
            except (ValueError, TypeError):
                args = {}
            entry = {"tool": call["name"], "error": call["is_error"]}
            if isinstance(args, dict):
                entry.update({key: args[key] for key in ("path", "paths", "pattern", "artifacts", "force") if key in args})
            if call["name"] in ("edit", "write"):
                entry["changed"] = bool(call.get("file_effect")) and not call["is_error"]
            if call["name"] in ("run_tests", "complete_task", "goal_complete"):
                entry["feedback"] = call.get("result_preview", "")[:280]
            batch.append(entry)
        if batch:
            result.append(batch)
    return result


def submission_metrics(folder, row):
    path = folder / "submission_events.json"
    events = read(path) if path.exists() else []
    for i, event in enumerate(events):
        if event["tool"] != "run_tests" or event["reproduction"] != "resolved":
            continue
        first = next((e for e in events[i + 1:] if e["tool"] == "complete_task"
                      and not e["call_id"].startswith("runtime-")), None)
        return {"green_at_request": event["request_count"], "hint_visible": bool(event["hint"]),
                "first_submission_step": first["requested_step"] if first else None,
                "first_submission_accepted": first["submitted"] if first else None,
                "submitted_in_green_batch": first["request_count"] == event["request_count"] if first else None,
                "requests_from_green_to_done": (row["requests"] - event["request_count"]
                                                if row["outcome"] == "done" else None)}
    return {"green_at_request": None}


def run_trial(case, folder, enabled, reference, *, compare_hint=False):
    data, ws, policy = setup(case, folder, enabled, compare_hint=compare_hint)
    before = manifest(ws.repo_dir)
    repo = data["repository_workflow"]
    agent, process, seconds = run_worker(folder / "public.json", folder / "agent.json", 600)
    seed = load_dict(folder / "seed.json")
    verdict = seed.get("public_reproduction", {}).get("verdict")
    if not seed or seed_signature(seed) != reference["signature"] or verdict != ("still_reproduces" if repo.get("public_reproduction") else None):
        raise RuntimeError(f"Unmatched initial conditions in {folder.name}")
    if compare_hint and seed["public_reproduction"]["current"]["observed"] != reference["B_initial_receipt"]["current"]["observed"]:
        raise RuntimeError("The plugin did not reproduce the same initial failure")
    requests = summarize_requests(folder / "requests.jsonl") or {}
    if not requests.get("succeeded") and agent.get("outcome") != "timeout":
        raise RuntimeError(f"No successful model response in {folder.name}. Inspect worker telemetry before repeating.")
    tested = observe(ws.repo_dir, repo, CASES[case.instance_id][1], None)
    save(folder / "public_check.json", tested)
    evaluation = grade(case, ws, before, policy, folder, repo)
    patch = patch_from_seed(ws, before, policy, evaluation, data["reproduction_review_seed"])
    return {"trial": folder.name, "arm": "B" if enabled else "A", "seed_verdict": verdict,
            "model": (agent.get("settings") or {}).get("model"), "routes": requests.get("routes"),
            "requests": requests.get("started"), "successful_requests": requests.get("succeeded"),
            "tool_calls": agent.get("tool_calls"), "tokens": agent.get("tokens"), "tokens_complete": agent.get("tokens_complete"),
            "outcome": agent.get("outcome"), "process": process, "worker_seconds": round(seconds, 2),
            "public_status": tested["status"], "upstream_passed": evaluation["passed"],
            "actions": actions(folder), "patch_from_seed": patch, "scope_violations": evaluation.get("scope_violations")}


def patch_from_seed(ws, before, policy, evaluation, seed):
    patch = {}
    for key in sorted(set(evaluation.get("changed", [])) | seed.keys()):
        if not policy.allows_write(Path(key)):
            continue
        initial = seed.get(key)
        if initial is None:
            initial = (subprocess.check_output(["git", "-C", str(ws.repo_dir), "show", "HEAD:" + key],
                                               env=clean_git_env()).decode() if key in before else "")
        final = ws.repo_dir / key
        updated = final.read_text(encoding="utf-8") if final.is_file() else ""
        diff = list(difflib.unified_diff(initial.splitlines(), updated.splitlines(), fromfile="draft/" + key,
                                         tofile="final/" + key, lineterm=""))
        if diff:
            patch[key] = "\n".join(diff)
    return patch


def main(output, stage, issue=ISSUE, *, compare_hint=False):
    case = next(c for c in load_candidates(repos=["pytest-dev/pytest"]) if c.instance_id == issue)
    if stage == "offline":
        output.mkdir(parents=True, exist_ok=False)
        offline = output / "offline"
        reference = preflight(case, offline, partial(setup, compare_hint=compare_hint), "reproduction_review_seed")
        first, second = [read(offline / str(i) / "seed.json") for i in range(2)]
        before, after = [read(offline / str(i) / "public.json") for i in range(2)]
        if compare_hint:
            if [p["repository_workflow"].pop("show_submission_hint") for p in (before, after)] != [False, True]:
                raise RuntimeError("Hint assignment mismatch")
            left, right = [s["public_reproduction"] for s in (first, second)]
            if (left["verdict"] != "still_reproduces" or left["current"]["observed"] != right["current"]["observed"]
                    or left["base"]["observed"] != right["base"]["observed"]
                    or not all("Public reproduction: still_reproduces" in s["run_tests"] for s in (first, second))):
                raise RuntimeError("Initial reproduction evidence differs between arms")
        else:
            after["repository_workflow"].pop("public_reproduction")
            if "public_reproduction" in first:
                raise RuntimeError("Control unexpectedly received reproduction evidence")
        for public in (before, after):
            public.pop("workspace")
        if before != after or second["public_reproduction"]["verdict"] != "still_reproduces":
            raise RuntimeError("Public input or initial feedback does not match the design")
        if len(reference["signature"]["pytest_nodes"]) != 2 or "Public reproduction: still_reproduces" not in second["run_tests"]:
            raise RuntimeError("Expected two passing public tests and observed B feedback")
        save(output / "preflight.json", {**reference, "issue": issue, "compare_hint": compare_hint,
                                         "B_initial_receipt": second["public_reproduction"]})
        print("Verified matching draft and public suite, with the expected reproduction feedback in each arm.", flush=True)
        return
    from dotenv import load_dotenv
    from core.llm_config import get_config
    load_dotenv(ROOT / ".env", override=False)
    os.environ["LLM_CONFIG_PATH"] = str(ROOT / "config.yaml")
    _, model = get_config(reload=True).resolve_tier("primary")
    if model != "gpt-6.2-sol":
        raise ValueError("Expected GPT-6.2 Sol")
    reference = read(output / "preflight.json")
    if (reference.get("issue", ISSUE) != issue or reference["base_commit"] != case.base_commit
            or reference.get("compare_hint", False) != compare_hint):
        raise ValueError("Selected task differs from the offline preflight")
    report = {"issue": issue, "source_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
              "worker_timeout_seconds": 600, "max_steps_per_flow": 48, "compare_hint": compare_hint, "trials": []}
    for index, arm in enumerate(("A", "B", "B", "A", "A", "B"), 1):
        folder = output / f"trial{index:02}"
        row = run_trial(case, folder, arm == "B", reference, compare_hint=compare_hint)
        if compare_hint:
            row["submission"] = submission_metrics(folder, row)
        row["repeat"] = (index + 1) // 2
        save(folder / "result.json", row)
        report["trials"].append(row)
        save(output / "results.json", report)
        print(folder.name, arm, row["outcome"], row["public_status"], row["upstream_passed"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--stage", choices=("offline", "live"), required=True)
    parser.add_argument("--issue", choices=tuple(CASES), default=ISSUE)
    parser.add_argument("--compare-submission-hint", action="store_true",
                        help="Keep public reproduction enabled in both arms and vary only the submission hint")
    args = parser.parse_args()
    main(args.output.resolve(), args.stage, args.issue, compare_hint=args.compare_submission_hint)
