"""Exercise the two natural Requests deliveries using fixed drafts and real tool calls."""
import argparse
import ast
from dataclasses import replace
import hashlib
from itertools import count
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent.create_agent import _build_agent
from evals.dev_acceptance.repository_intent import bind_request, resolve_request
from evals.dev_acceptance.repository_runtime import configure_repository_tools, public_validation_runner
from evals.dev_acceptance.run import save
from .replay_implementation_evidence import ARCHIVE, CONTROLS, TEST
from .repo_intent_shadow import DATA, requests_for
from .repo_pilot import fresh_workspace, grade_changes, load_candidates, manifest
from tools.executor import ToolCall
from tools.workspace_policy import WorkspacePolicy


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def exercise(case, folder, text, expected):
    archive = ARCHIVE / case.instance_id
    public = json.loads((archive / "public.json").read_text(encoding="utf-8"))
    policy = WorkspacePolicy.from_dict(public["file_policy"])
    ws = fresh_workspace(case, folder / "workspace", archive / "grader")
    root = ws.repo_dir
    before = manifest(root)
    decision, _ = resolve_request(text, root)
    spec, repo = bind_request(decision, policy, public["repository_workflow"])
    control = CONTROLS[case.instance_id]
    source = control["implementation"]
    regression = spec.acceptance == "buggy_regression"
    require(regression == (expected == "regression"), "Resolved contract differs from the requested delivery")
    report = {"request": text, "raw_plan": decision.spec.plan.to_dict(), "raw_acceptance": decision.spec.acceptance,
              "confirmation_required": decision.requires_confirmation, "plan": spec.plan.to_dict(),
              "acceptance": spec.acceptance, "image": repo["docker_image"], "attempts": {}}
    with patch.dict(os.environ, OPENCLAW_SANDBOX_ROOT=str(root), OPENCLAW_NONINTERACTIVE="1"):
        rt = _build_agent(root, root)
        rt.goal.reset(text, spec)
        configure_repository_tools(rt, spec, repo, folder)
        rt.context.update(public_validation_paths=tuple(repo["public_tests"]),
                          public_validation_runner=public_validation_runner(root, repo, folder, failure_locations=True))
        seq = count()

        def call(name, **args):
            result = rt.executor.execute(ToolCall(str(next(seq)), name, args))
            require(not result.is_error, result.content)
            return result

        if regression:
            marker = "class Response("
            require((root / source).read_text(encoding="utf-8").count(marker) == 1, "invalid edit control")
            denied = rt.executor.execute(ToolCall("scope", "edit", {
                "path": source, "old_text": marker, "new_text": "# scope probe\n" + marker}))
            require(denied.is_error and "[scope]" in denied.content
                    and hashlib.sha256((root / source).read_bytes()).hexdigest() == before[source],
                    "source edit did not fail closed")
            report["source_edit_denied"] = denied.content
        else:
            draft = (archive / "agent_workspace" / source).read_bytes()
            artifacts = json.loads((archive / "agent.json").read_text(encoding="utf-8"))["completion"]["artifacts"]
            digest = hashlib.sha256(draft).hexdigest()
            require({k.replace("\\", "/"): v for k, v in artifacts.items()}.get(source) == digest
                    and digest != before[source], "archived source digest mismatch")
            call("write", path=source, content=draft.decode("utf-8"))
        for name in ("weak", "error", "strong"):
            call("write", path=TEST, content=control[name])
            run = call("run_tests", **({"paths": json.dumps([TEST])} if regression else {}))
            if regression:
                evidence = run.metadata["buggy_regression"]
                verdict = evidence["status"]
                wanted = {"weak": "all_passed", "error": "fixture_error", "strong": "call_failed"}[name]
                nodes = [node for command in run.metadata["verification"]["commands"]
                         for node in (command.get("pytest") or {}).get("items", [])]
            else:
                evidence = run.metadata["paired_tests"]
                verdict = evidence["verdict"]
                wanted = {"weak": "passes_both", "error": "unusable_execution", "strong": "distinguishes_change"}[name]
                nodes = list(evidence["base"]["nodes"].values())
                require(run.metadata["test_ok"], "public tests failed")
            require(verdict == wanted, f"{name}: expected {wanted}, observed {verdict}")
            if name == "strong":
                blocks = [n for n in ast.walk(ast.parse(control[name])) if isinstance(n, ast.With)]
                require(len(blocks) == 2, "expected exactly two exception checks")
                second = max(blocks, key=lambda n: n.lineno)
                locations = [n.get("failure_locations", {}).get("call", {}) for n in nodes if n["file"] == TEST]
                require(any(loc.get("file") == TEST and second.lineno <= loc.get("line", 0) <= second.end_lineno
                            for loc in locations), f"expected a failure in the second read block, got {nodes}")
                if not regression:
                    partial = call("complete_task", step_id=0, artifacts=[source])
                    require(not partial.metadata.get("step_receipt"), "accepted incomplete submission")
                    report["incomplete_submission"] = partial.content
            submission = call("complete_task", step_id=0, artifacts=[TEST] if regression else [source, TEST])
            accepted = bool(submission.metadata.get("step_receipt"))
            require(accepted == (name == "strong"), submission.content)
            attempt = {"evidence": evidence, "accepted": accepted, "submission": submission.content,
                       "observed_nodes": nodes}
            if not accepted:
                end = call("goal_complete")
                require(rt.goal.active and rt.goal.progress.index == 0, "closed on invalid evidence")
                attempt["finish_rejection"] = end.content
            report["attempts"][name] = attempt
            print(expected, name, verdict, flush=True)
        if not regression:
            report["public_tests"] = {node["nodeid"]: node["phases"]["call"]["outcome"]
                                      for command in run.metadata["verification"]["commands"]
                                      for node in (command.get("pytest") or {}).get("items", [])}
        if repo.get("build_profile"):
            build = call("run_project_command", operation="build")
            require(build.metadata.get("build_ok"), build.content)
            report["build_passed"] = True
        call("goal_complete")
        require(rt.goal.outcome == "done", "valid submission did not finish")
        report.update(workflow_outcome=rt.goal.outcome, artifacts=rt.goal.completion["artifacts"])
    # The grader follows the human request and grades in fresh checkouts after runtime completion.
    grade = grade_changes(case, ws, before, replace(policy, tests_only=expected == "regression"),
                          folder / "grading", repo["python"], docker_image=repo["docker_image"])
    report["grade"] = {k: v for k, v in grade.items() if k in ("passed", "changed", "scope_violations", "differential")}
    report["grade"]["trials"] = {k: {key: v[key] for key in ("exit_code", "target", "regression") if key in v}
                                 for k, v in grade["trials"].items()}
    return report


def replay(output):
    name = "psf__requests-5087"
    issue = json.loads(DATA.read_text(encoding="utf-8"))[name]
    case = next(c for c in load_candidates(repos=["psf/requests"]) if c.instance_id == name)
    output.mkdir(parents=True, exist_ok=True)
    report = {"issue": name, "base_commit": case.base_commit, "model_calls": 0, "deliveries": {}}
    with TemporaryDirectory(dir=output, ignore_cleanup_errors=True) as temp:
        for text, expected in requests_for(issue):
            report["deliveries"][expected] = exercise(case, Path(temp) / expected, text, expected)
    save(output / "replay.json", report)
    require(all(d["grade"]["passed"] for d in report["deliveries"].values()),
            "independent grading failed, see replay.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    replay(parser.parse_args().output.resolve())
