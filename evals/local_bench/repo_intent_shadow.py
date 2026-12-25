"""Score paired user requests on public repository checkouts without running the agent."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.contracts import scope_for
from agent.goal_resolver import Goal
from evals.dev_acceptance.repository_intent import bind_request, resolve_request
from evals.dev_acceptance.run import save
from tools.workspace_policy import WorkspacePolicy

DATA = Path(__file__).resolve().parents[1] / "data" / "repo_intent_pairs.json"
# Human expectations are used only after resolution and binding.
EXPECTED = {
    "regression": ("goal", ["test_generation"], False, True, "buggy_regression", "buggy_vs_reference"),
    "fix_tests": ("goal", ["bugfix", "test_generation"], True, True, "paired_tests", "upstream_tests"),
    "feature_tests": ("goal", ["feature", "test_generation"], True, True, "paired_tests", "upstream_tests"),
    "run": ("chat", ["verification"], False, False, "read_only_test_request", None),
    "explain": ("chat", ["analysis"], False, False, "explanation", None),
}


def requests_for(issue):
    for instruction, expected in issue["requests"]:
        yield issue["context"] + "\n\n" + instruction, expected


def probe(spec, probes):
    return [{name: scope_for(spec, task).permits(path, write=True) for name, path in probes.items()}
            for task in spec.plan.tasks]


def inspect_issue(issue, root, policy, environment):
    probes = {name: root / issue[name] for name in ("source", "protected")}
    probes["new_test"] = root / policy.test_roots[0] / "test_submission_behavior.py"
    if (not all(p.is_file() for p in (probes["source"], probes["protected"])) or probes["new_test"].exists()
            or policy.allows_write(probes["protected"].relative_to(root))):
        raise ValueError("invalid probes for this checkout")
    rows = []
    for text, label in requests_for(issue):
        decision, cascade = resolve_request(text, root)
        category = type(decision).__name__.lower()
        raw = {"decision": category, "reason": decision.reason, "trail": cascade.trail}
        delivery, permissions, acceptance = [], [], None
        binding = {}
        if isinstance(decision, Goal):
            spec = decision.spec
            delivery = [t.workflow for t in spec.plan.tasks if t.mutating]
            raw.update(plan=spec.plan.to_dict(), acceptance=spec.acceptance, writes=probe(spec, probes),
                       requires_confirmation=decision.requires_confirmation)
            try:
                bound, _ = bind_request(decision, policy, environment)
            except ValueError as exc:
                binding["unavailable"] = str(exc)
            else:
                permissions = probe(bound, probes)
                paired = any("paired_tests" in t.constraints for t in bound.plan.tasks)
                acceptance = "paired_tests" if paired else bound.acceptance
                binding.update(plan=bound.plan.to_dict(), acceptance=bound.acceptance, writes=permissions)
        elif category == "chat":
            if decision.reason == "test_request":
                delivery, acceptance = ["verification"], "read_only_test_request"
            elif decision.reason == "explain":
                delivery, acceptance = ["analysis"], "explanation"
        mode, flows, source, test, gate, grader = EXPECTED[label]
        expected_writes = {"source": source, "new_test": test, "protected": False}
        writes = {key: any(p[key] for p in permissions) for key in probes}
        matches = {"decision": category == mode, "delivery": delivery == flows, "writes": writes == expected_writes,
                   "acceptance": acceptance == gate}
        rows.append({"request": text, "expected": {"label": label, "delivery": flows, "writes": expected_writes,
                     "runtime": gate, "independent_check": grader}, "raw": raw, "binding": binding,
                     "delivery": delivery, "effective_writes": writes, "runtime": acceptance, "matches": matches})
    return {"probes": {k: p.relative_to(root).as_posix() for k, p in probes.items()}, "rows": rows}


def shadow(output):
    from evals.local_bench.replay_implementation_evidence import ARCHIVE
    from evals.local_bench.repo_pilot import fresh_workspace, load_candidates

    issues = json.loads(DATA.read_text(encoding="utf-8"))
    cases = {c.instance_id: c for c in load_candidates(repos=["psf/requests", "pallets/flask", "pytest-dev/pytest"])}
    output.mkdir(parents=True, exist_ok=True)
    reports = {}
    with TemporaryDirectory(dir=output, ignore_cleanup_errors=True) as temp:
        for name, issue in issues.items():
            public = json.loads((ARCHIVE / name / "public.json").read_text(encoding="utf-8"))
            root = fresh_workspace(cases[name], Path(temp) / name, ARCHIVE / name / "grader").repo_dir
            policy = WorkspacePolicy.from_dict(public["file_policy"])
            reports[name] = inspect_issue(issue, root, policy, public["repository_workflow"])
            reports[name]["base_commit"] = cases[name].base_commit
    rows = [row for report in reports.values() for row in report["rows"]]
    summary = {"issues": len(reports), "requests": len(rows),
               "all_fields": sum(all(r["matches"].values()) for r in rows),
               **{k: sum(r["matches"][k] for r in rows) for k in rows[0]["matches"]}}
    save(output / "shadow.json", {"model_calls": 0, "summary": summary, "issues": reports})
    print(summary, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    shadow(parser.parse_args().output.resolve())
