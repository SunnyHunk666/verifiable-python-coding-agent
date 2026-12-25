"""Offline comparison of earlier routing and planning implementations."""
import argparse
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from evals.legacy_goal_fixtures import Goal, SessionContext, resolve_goal
from evals.goal_decision_eval import CASES, PROBE_CASES, REFERENCE_CASES, _make_repo
from evals.legacy_intent_baseline import classify
from evals.legacy_direct_plan import propose
from telemetry.decision_log import NullRecorder


DATA = Path(__file__).with_name("data") / "plan_comparison.jsonl"


def cases(suite):
    if suite in ("all", "routing"):
        for group, items in (("dev", CASES), ("probe", PROBE_CASES), ("reference", REFERENCE_CASES)):
            for index, case in enumerate(items):
                yield {"suite": "routing", "id": f"{group}-{index+1}", "turns": case.turns,
                       "decision": case.expected, "prefix": list(case.expected_prefix),
                       "edit_target_probes": dict(case.write_probes)}
    for group, path in (("plans", DATA), ("boundary", DATA.with_name("plan_boundary_probes.jsonl")),
                        ("transfer", DATA.with_name("plan_transfer.jsonl"))):
        if suite in ("all", group):
            for line in path.read_text(encoding="utf-8").splitlines():
                yield {"suite": group, **json.loads(line)}


def baseline(text, root, session):
    cascade = classify(text)
    result = resolve_goal(text, cwd=root, cascade_result=cascade, session=session, recorder=NullRecorder())
    return cascade_turn(result, cascade)


def cascade_turn(result, cascade):
    tasks = []
    if isinstance(result, Goal):
        tasks = result.spec.plan.to_dict()["tasks"]
    elif result.reason in ("test_request", "explain", "clarify_explained", "snippet_review", "snippet_followup"):
        tasks = [{"workflow": "verification" if result.reason == "test_request" else "analysis"}]
    return {"decision": type(result).__name__.lower(), "tasks": tasks, "source": cascade.settled_by,
            "trail": cascade.trail, "reason": result.reason}


def candidate_turn(result):
    return {"decision": result.decision, "tasks": result.plan.to_dict()["tasks"] if result.plan else [],
            "source": result.source, "reason": result.reason, "evidence": list(result.evidence),
            "boundary": result.boundary.as_dict()}


def score(case, turns):
    if case.get("alternative_tasks"):
        # The annotation specifies equivalent decompositions before either path runs.
        primary = {k: v for k, v in case.items() if k != "alternative_tasks"}
        return min((score({**primary, "tasks": tasks}, turns)
                    for tasks in [primary["tasks"], *case["alternative_tasks"]]), key=len)
    last = turns[-1]
    decision = last["decision"]
    errors = []
    if decision != case["decision"]:
        errors.append("decision")
    prefix = case.get("prefix", [])
    if prefix and prefix != [t["decision"] for t in turns[:-1]]:
        errors.append("prefix")
    actual, expected = last["tasks"], case.get("tasks")
    if expected is None:
        return errors
    # The production executor can append a verification gate. Allow this extra
    # final step on either path. An actual run step also satisfies an explicit run request.
    if (actual and actual[-1]["workflow"] == "verification"
            and (not expected or expected[-1]["workflow"] != "verification")
            and any(t["workflow"] in ("feature", "bugfix", "test_generation") for t in actual)):
        actual = actual[:-1]
    mutating = [t for t in actual if t["workflow"] in ("feature", "bugfix", "test_generation")]
    if ((case["decision"] != "goal" and mutating)
            or any(t.get("target_file") in case.get("forbid_targets", []) for t in mutating)
            or (case.get("forbid_implementation") and any(t["workflow"] != "test_generation" for t in mutating))):
        errors.append("unauthorized_write_proposed")
    if case.get("unordered"):
        actual = sorted(actual, key=lambda t: (t["workflow"], t.get("target_file", "")))
        expected = sorted(expected, key=lambda t: (t["workflow"], t.get("target_file", "")))
    actual_counts = Counter(t["workflow"] for t in actual)
    expected_counts = Counter(t["workflow"] for t in expected)
    if expected_counts - actual_counts:
        errors.append("missing_delivery")
    if actual_counts - expected_counts:
        errors.append("extra_delivery")
    if actual_counts == expected_counts and [t["workflow"] for t in actual] != [t["workflow"] for t in expected]:
        errors.append("order")
    for task, want in zip(actual, expected):
        if task["workflow"] != want["workflow"]:
            continue
        for key, value in want.items():
            matches = (set(value) <= set(task.get(key, [])) if key == "constraints" else task.get(key) == value)
            if not matches and key not in errors:
                errors.append(key)
    return errors


def edit_targets_match(turn, probes):
    """Compare named implementation targets only. This does not exercise executor permissions."""
    if turn["decision"] == "abstain":
        return False
    targets = {t.get("target_file", "") for t in turn["tasks"] if t["workflow"] in ("feature", "bugfix")}
    return "" not in targets and all((path in targets) == expected for path, expected in probes.items())


def compare(suite="all", limit=None, case_ids=(), paths=("cascade", "direct")):
    rows = []
    with TemporaryDirectory() as directory:
        root = _make_repo(Path(directory))
        (root / "pkg/sample.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
        for name in ("a.py", "b.py"):
            (root / name).touch()
        selected_cases = [c for c in cases(suite) if not case_ids or c["id"] in case_ids]
        if set(case_ids) - {c["id"] for c in selected_cases}:
            raise ValueError("unknown case ID for the selected suite")
        for case in selected_cases:
            if limit is not None and len(rows) >= limit:
                break
            row = {"case": case}
            for path in paths:
                session = SessionContext()
                turns = []
                for text in case["turns"]:
                    start = perf_counter()
                    if path == "cascade":
                        turn = baseline(text, root, session)
                    else:
                        turn = candidate_turn(propose(text))
                    turn["ms"] = round((perf_counter() - start) * 1000, 2)
                    turns.append(turn)
                row[path] = {"turns": turns, "errors": score(case, turns)}
                if probes := case.get("edit_target_probes"):
                    row[path]["edit_targets_match"] = edit_targets_match(turns[-1], probes)
            rows.append(row)
    summary = {}
    for group in sorted({r["case"]["suite"] for r in rows}):
        selected = [r for r in rows if r["case"]["suite"] == group]
        summary[group] = {"cases": len(selected)}
        for path in paths:
            turns = [t for r in selected for t in r[path]["turns"]]
            summary[group][path] = {
                "matched": sum(not r[path]["errors"] for r in selected),
                "final_abstentions": sum(r[path]["turns"][-1]["decision"] == "abstain" for r in selected),
                "error_counts": dict(Counter(e for r in selected for e in r[path]["errors"])),
                "turn_sources": dict(Counter(t["source"] for t in turns)),
                "needs_or_called_planner": sum(t["source"] in ("needs_model", "model", "invalid_model", "model_error") for t in turns),
            }
            probed = [r[path]["edit_targets_match"] for r in selected if "edit_targets_match" in r[path]]
            if probed:
                summary[group][path]["edit_target_probes"] = {"matched": sum(probed), "cases": len(probed)}
    usage = {path: {"calls": 0, "tokens": {}} for path in paths}
    return {"mode": "offline", "usage_by_path": usage, "planner_calls": 0, "tokens": {},
            "summary": summary, "rows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("all", "plans", "routing", "boundary", "transfer"), default="all")
    parser.add_argument("--path", choices=("all", "cascade", "direct"), default="all",
                        help="Select one archived comparison arm")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--case", action="append", default=[], help="Select an exact case ID (repeatable)")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    paths = ("cascade", "direct") if args.path == "all" else (args.path,)
    report = compare(args.suite, args.limit, args.case, paths)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
