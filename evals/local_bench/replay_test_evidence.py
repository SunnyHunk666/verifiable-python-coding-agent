"""Replay public verification receipts and audit the Flask #4992 API disagreement offline."""
import argparse
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

from agent.create_agent import _build_agent, _finish_verified_goal
from evals.dev_acceptance.repository_container import command
from evals.dev_acceptance.repository_runtime import configure_repository_tools, public_validation_runner, repository_spec
from evals.dev_acceptance.run import ROOT, save
from evals.local_bench.repo_pilot import fresh_workspace, load_candidates
from tools.executor import ToolCall
from tools.workspace_policy import WorkspacePolicy


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def replay(case, source, folder):
    public = read(source / "public.json")
    repo = public["repository_workflow"]
    workspace = fresh_workspace(case, folder / "workspace", source / "grader").repo_dir
    policy = WorkspacePolicy.from_dict(public["file_policy"])
    spec = repository_spec(workspace, public["goal"], policy, repo)
    checks = []
    with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(workspace), OPENCLAW_NONINTERACTIVE="1"):
        runtime = _build_agent(workspace, workspace)
        runtime.goal.reset(public["goal"], spec)
        configure_repository_tools(runtime, spec, repo, folder)
        ctx = runtime.context
        ctx["public_validation_paths"] = tuple(repo["public_tests"])
        ctx["public_validation_runner"] = public_validation_runner(workspace, repo, folder)
        for step in read(source / "trace.json"):
            for index, entry in enumerate(step["tool_calls"]):
                name = entry["name"]
                if name not in ("edit", "write", "run_tests", "complete_task", "goal_complete"):
                    continue
                cid = f"{step['seq']}-{index}"
                result = runtime.executor.execute(ToolCall(cid, name, json.loads(entry["arguments"])))
                if result.is_error:
                    raise RuntimeError(result.content)
                if name == "run_tests":
                    checks.append(result.metadata["test_ok"])
        if runtime.goal.active:
            _finish_verified_goal(ctx, "replay", trigger="verified_plan")
        report = runtime.goal.completion
        if not report or report["outcome"] != "done":
            raise RuntimeError("Historical workflow completion did not reproduce")
        for name in report["artifacts"]:
            if (workspace / name).read_bytes() != (source / "agent_workspace" / name).read_bytes():
                raise ValueError(f"Archived artifact differs: {name}")
    return {"base_commit": case.base_commit, "image": repo["docker_image"], "checks": checks,
            "artifacts": report["artifacts"], "verification": report["verification"], "text": report["text"]}


FLASK_PROBE = """
import json, tempfile, tomllib
from pathlib import Path
import flask
from flask import Config
assert Path(flask.__file__).resolve().is_relative_to(Path('/workspace/src'))
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    (root / 'config.toml').write_text('ANSWER = 42')
    (root / 'config.json').write_text('{"ANSWER": 42}')
    outcomes = {}
    for label, file, loader, kwargs in [
        ('issue_mode_b', 'config.toml', tomllib.load, {'mode': 'b'}),
        ('default_text', 'config.json', json.load, {}),
        ('upstream_text_false', 'config.toml', tomllib.load, {'text': False}),
    ]:
        cfg = Config(tmp)
        try:
            outcomes[label] = cfg.from_file(file, loader, **kwargs) is True and cfg['ANSWER'] == 42
        except TypeError as exc:
            outcomes[label] = str(exc)
    print(json.dumps(outcomes))
"""


def main(archive, output):
    output.mkdir(parents=True, exist_ok=False)
    rows = {r["id"]: r for r in read(archive / "results.json")["tasks"]}
    cases = {c.instance_id: c for c in load_candidates(repos=["pytest-dev/pytest"])}
    results = {}
    for name in ("pytest-dev__pytest-8124", "pytest-dev__pytest-7673"):
        row = rows[name]
        result = replay(cases[name], archive / row["directory"], output / name)
        result["archived_grader_passed"] = row["grade"]["passed"]
        trials = row["grade"]["trials"]
        if "submission" in trials:
            result["archived_target_outcomes"] = trials["submission"]["target"]
        else:
            result["archived_differential"] = {state: {"exit_code": trial["exit_code"], "items": trial["items"]}
                                               for state, trial in trials.items()}
        results[name] = result
    name = "pallets__flask-4992"
    source = archive / rows[name]["directory"]
    repo = read(source / "public.json")["repository_workflow"]
    probes = {}
    for label, folder in (("base", "before/workspace"), ("submission", "agent_workspace"),
                          ("reference", "reference/workspace")):
        argv = command(source / folder, repo["docker_image"], ["-c", FLASK_PROBE], 20,
                       package_root=repo["package_root"])
        probe = subprocess.run(argv, check=True, capture_output=True, text=True, timeout=30)
        probes[label] = json.loads(probe.stdout)
    results[name] = {"image": repo["docker_image"], "public_api_probe": probes,
                     "archived_counts": rows[name]["grade"]["trials"]["submission"]["counts"],
                     "archived_grader_passed": rows[name]["grade"]["passed"]}
    save(output / "replay.json", results)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=ROOT / "evals/reports/gpt62_sol_docker30_live01")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = main(args.archive.resolve(), args.output.resolve())
    for case_id, record in report.items():
        print(case_id, record.get("text") or record["public_api_probe"])
