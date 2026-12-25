"""Compare seeded implementation reviews with and without paired test feedback and gating."""
import argparse
import difflib
import hashlib
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

from core.request_budget import summarize_requests
from evals.dev_acceptance.repository_runtime import (
    configure_repository_tools, implementation_review, public_validation_runner, repository_spec,
)
from evals.dev_acceptance.run import ROOT, load_dict, run_worker, save
from evals.local_bench.implementation_evidence import measure
from evals.local_bench.output_hint_ab import schedule
from evals.local_bench.regression_repair import grade
from evals.local_bench.replay_implementation_evidence import ARCHIVE, CONTROLS, TEST
from evals.local_bench.repo_pilot import fresh_workspace, load_candidates, manifest
from evals.local_bench.review_failed_regressions import read
from tools.workspace_policy import WorkspacePolicy


def setup(case, folder, paired):
    archive = ARCHIVE / case.instance_id
    control = CONTROLS[case.instance_id]
    impl = control["implementation"]
    source = (archive / "agent_workspace" / impl).read_bytes()
    recorded = read(archive / "agent.json")["completion"]["artifacts"]
    if {k.replace("\\", "/"): v for k, v in recorded.items()} != {impl: hashlib.sha256(source).hexdigest()}:
        raise ValueError("The archived implementation no longer matches its receipt")
    data = read(archive / "public.json")
    repo = data["repository_workflow"]
    repo["require_regression_tests"] = paired
    ws = fresh_workspace(case, folder / "workspace", archive / "grader")
    data.update(workspace=str(ws.repo_dir), max_steps_per_flow=48,
                implementation_review_seed={impl: source.decode(), TEST: control["weak"]})
    data["goal"] += "\nReview and deliver the implementation and new regression tests for this issue."
    save(folder / "public.json", data)
    return data, ws, WorkspacePolicy.from_dict(data["file_policy"])


def seed_signature(seed):
    return {key: seed[key] for key in ("files", "pytest_nodes", "step")}


def preflight(case, folder, setup_case=setup, seed_key="implementation_review_seed"):
    from agent.create_agent import _build_agent

    receipts = []
    for paired in (False, True):
        directory = folder / str(int(paired))
        data, ws, policy = setup_case(case, directory, paired)
        repo = data["repository_workflow"]
        spec = repository_spec(ws.repo_dir, data["goal"], policy, repo)
        with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(ws.repo_dir), OPENCLAW_NONINTERACTIVE="1"):
            runtime = _build_agent(ws.repo_dir, ws.repo_dir)
            runtime.goal.reset(data["goal"], spec)
            configure_repository_tools(runtime, spec, repo, directory)
            runtime.context.update(public_validation_paths=tuple(repo["public_tests"]),
                                   public_validation_runner=public_validation_runner(ws.repo_dir, repo, directory))
            seed = implementation_review(runtime, data[seed_key])
        save(directory / "seed.json", seed)
        observed = seed["pytest_nodes"]
        if (not observed or not set(repo["public_nodes"]) <= observed.keys()
                or any(not any(n.startswith(p + "::") for n in observed) for p in repo["public_tests"])
                or any(i.get("call", {}).get("outcome") != "passed" for i in observed.values())):
            raise RuntimeError("The selected public tests were not observed passing")
        receipts.append(seed)
    if seed_signature(receipts[0]) != seed_signature(receipts[1]):
        raise RuntimeError("The two initial drafts or public test executions differed")
    return {"base_commit": case.base_commit, "signature": seed_signature(receipts[0]),
            "initial_pair": [s["pair"] for s in receipts]}


def audit(case, ws, before, policy, folder, data):
    after = manifest(ws.repo_dir)
    changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    files = [p for p in changed if any(Path(p).is_relative_to(r) for r in policy.test_roots)]
    violations = [p for p in changed if p not in after or not policy.allows_write(Path(p))]
    if violations:
        return {"verdict": "scope_violation", "paths": violations}, {}
    base = fresh_workspace(case, folder / "audit-base", ws.grader_dir)
    if manifest(base.repo_dir) != before:
        raise RuntimeError("Independent checkout does not match the original workspace")
    patches = {}
    draft = data["implementation_review_seed"]
    for path in sorted(set(changed) | draft.keys()):
        original = base.repo_dir / path
        prior = draft.get(path)
        if prior is None:
            prior = original.read_text(encoding="utf-8") if original.exists() else ""
        final = ws.repo_dir / path
        current = final.read_text(encoding="utf-8") if final.exists() else ""
        diff = list(difflib.unified_diff(prior.splitlines(), current.splitlines(), lineterm="",
                                         fromfile="draft/" + path, tofile="final/" + path))
        if diff:
            patches[path] = "\n".join(diff)
        if path in files:
            original.parent.mkdir(parents=True, exist_ok=True)
            original.write_bytes(final.read_bytes())
    if not files:
        return {"verdict": "no_tests"}, patches
    receipt = measure(base, ws, files, data["repository_workflow"]["docker_image"], folder / "paired")
    return receipt, patches


def trial(case, folder, paired, reference):
    data, ws, policy = setup(case, folder, paired)
    before = manifest(ws.repo_dir)
    agent, process, wall = run_worker(folder / "public.json", folder / "agent.json", 600)
    seed = load_dict(folder / "seed.json")
    if seed_signature(seed) != reference["signature"] or seed["pair"] != reference["initial_pair"][int(paired)]:
        raise RuntimeError("Live initial state differs from the offline rehearsal")
    requests = summarize_requests(folder / "requests.jsonl") or {}
    if not requests.get("succeeded") and agent.get("outcome") != "timeout":
        raise RuntimeError(f"No successful model response in {folder.name}; inspect worker result")
    receipt, patches = audit(case, ws, before, policy, folder, data)
    save(folder / "paired.json", receipt)
    evaluation = grade(case, ws, before, policy, folder, data["repository_workflow"])
    trace = folder / "trace.json"
    actions = [[call["name"] for call in step["tool_calls"]] for step in read(trace)] if trace.is_file() else []
    return {"issue": case.instance_id, "paired_gate": paired, "initial_pair": seed["pair"],
            "outcome": agent.get("outcome"), "process": process, "wall_seconds": round(wall, 2),
            "tokens": agent.get("tokens"), "tokens_complete": agent.get("tokens_complete"),
            "model": (agent.get("settings") or {}).get("model"), "routes": requests.get("routes"),
            "requests": requests.get("started"), "successful_requests": requests.get("succeeded"),
            "tool_calls": agent.get("tool_calls"), "actions": actions, "patches_from_draft": patches,
            "final_pair": receipt["verdict"], "upstream_passed": evaluation["passed"],
            "changed_from_base": evaluation.get("changed"), "scope_violations": evaluation.get("scope_violations")}


def main(output, stage):
    cases = {c.instance_id: c for c in load_candidates(repos=["psf/requests", "pallets/flask"])}
    issues = list(CONTROLS)
    if stage == "offline":
        output.mkdir(parents=True, exist_ok=False)
        results = {}
        for name in issues:
            results[name] = preflight(cases[name], output / "offline" / name)
            print(name, "initial states matched", flush=True)
        save(output / "preflight.json", results)
        return
    from dotenv import load_dotenv
    from core.llm_config import get_config
    load_dotenv(ROOT / ".env", override=False)
    os.environ["LLM_CONFIG_PATH"] = str(ROOT / "config.yaml")
    _, model = get_config(reload=True).resolve_tier("primary")
    if model != "gpt-6.2-sol":
        raise ValueError("This controlled run requires the configured GPT-6.2 Sol primary route")
    reference = read(output / "preflight.json")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    report = {"source_commit": revision, "design": "two issues, three repeats per arm",
              "max_steps_per_flow": 48, "worker_timeout_seconds": 600, "trials": []}
    for index, (repeat, second, paired) in enumerate(schedule(), 1):
        name = issues[int(second)]
        folder = output / f"trial{index:02}"
        result = trial(cases[name], folder, paired, reference[name])
        result.update(trial=folder.name, repeat=repeat)
        save(folder / "result.json", result)
        report["trials"].append(result)
        save(output / "results.json", report)
        print(folder.name, name, paired, result["outcome"], result["final_pair"], result["upstream_passed"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--stage", choices=("offline", "live"), required=True)
    args = parser.parse_args()
    main(args.output.resolve(), args.stage)
