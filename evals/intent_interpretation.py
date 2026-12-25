"""Compare the live resolver's decision with a shadow interpretation; offline by default."""
import argparse
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from evals.legacy_goal_fixtures import SessionContext
from evals.goal_decision_eval import _make_repo
from evals.intent_model import MeteredClient
from evals.plan_comparison import baseline
from intent.interpretation import _decode, interpret
from intent.interpretation_schema import FORMAT


DATA = Path(__file__).with_name("data") / "intent_interpretation.jsonl"
FRESH = DATA.with_name("intent_interpretation_fresh.jsonl")
RUBRIC = DATA.with_name("intent_interpretation_rubric_v2.json")


def _decision(route):
    if route == "workspace_change":
        return "goal"
    if route in ("clarify", "abstain"):
        return route
    return "chat"


def _axes(expected, reading):
    deliveries = sorted(d.value for d in reading.deliveries) if reading else None
    return _score_axes(expected, deliveries, reading.suggested_route if reading else "abstain")


def _score_axes(expected, deliveries, actual_route):
    route = expected["route"]
    readiness = expected.get("acceptable_readiness", [expected.get("readiness", "clarify" if route == "clarify" else "ready")])
    actual = None if actual_route == "abstain" else ("clarify" if actual_route == "clarify" else "ready")
    return {
        "expected_deliveries": sorted(expected["deliveries"]),
        "delivery_correct": deliveries is not None and sorted(deliveries) == sorted(expected["deliveries"]),
        "acceptable_readiness": readiness, "actual_readiness": actual, "readiness_correct": actual in readiness,
    }


def replay_core(archive_path):
    """Isolate new deterministic bindings and rubric changes. Never regenerate semantic replies."""
    archive = json.loads(archive_path.read_text(encoding="utf-8"))
    if archive["dataset_sha256"] != sha256(DATA.read_bytes()).hexdigest():
        raise ValueError("archived report does not match the core dataset")
    overrides = json.loads(RUBRIC.read_text(encoding="utf-8"))
    rows = []
    for case in archive["rows"]:
        expected = {**case["expected"], **overrides.get(case["id"], {})}
        old = case["candidate"]
        deliveries = [v["value"] for v in old["reading"]["deliveries"]] if old["reading"] else None
        before = _score_axes(expected, deliveries, old["route"])
        turns = case["turns"]
        replacement = interpret(turns[-1], tuple(turns[:-1]))
        if replacement.reading:
            after = _axes(expected, replacement.reading)
            route = replacement.reading.suggested_route
        elif old["source"] == "rules":
            route = "abstain"
            after = _score_axes(expected, None, route)
        else:
            route, after = old["route"], before
        rows.append({"id": case["id"], "archived_route": old["route"], "replayed_route": route,
                     "archived_v2": before, "replayed_v2": after})
    summary = {stage: {axis: sum(row[stage][axis] for row in rows)
                       for axis in ("delivery_correct", "readiness_correct")}
               for stage in ("archived_v2", "replayed_v2")}
    return {"mode": "offline_core_replay", "archive": archive_path.name, "dataset_sha256": archive["dataset_sha256"],
            "rubric_version": 2, "rubric_sha256": sha256(RUBRIC.read_bytes()).hexdigest(),
            "planner_calls": 0, "summary": {"all": summary}, "rows": rows}


def _errors(expected, reading):
    if reading is None:
        return ["abstained"]
    errors = []
    actual = {
        "expression": reading.expression.value,
        "actions": list(dict.fromkeys(a.kind.value for a in reading.actions)),
    }
    if "unresolved" in expected:
        actual["unresolved"] = sorted(reading.unresolved)
    axes = _axes(expected, reading)
    if not axes["delivery_correct"]:
        errors.append("deliveries")
    if not axes["readiness_correct"]:
        errors.append("readiness")
    for field, value in actual.items():
        if value != expected.get(field, []):
            errors.append(field)
    for role in ("targets", "references"):
        files = {c.path for action in reading.actions for c in getattr(action, role) if c.path}
        # For a compound request, reference ownership is annotated per action.
        # A test may read the implementation changed by a different action.
        if role == "references" and expected.get("bindings"):
            continue
        if role in expected and files != set(expected[role]):
            errors.append(role)
    for binding in expected.get("bindings", []):
        candidates = [a for a in reading.actions if a.kind.value == binding["action"]]
        if not any(all(set(binding[role]) == {c.path for c in getattr(a, role) if c.path}
                       for role in ("targets", "references") if role in binding) for a in candidates):
            errors.append("action_binding")
    for part in expected.get("constraint_contains", []):
        if not any(part in c.value for c in reading.constraints):
            errors.append("constraints")
            break
    return errors


def _summary(rows, arm):
    decisions = [row[arm]["decision"] for row in rows]
    pairs = []
    for row, decision in zip(rows, decisions):
        expected = row["expected"]
        allowed = {_decision(expected["route"])}
        if "clarify" in expected.get("acceptable_readiness", []):
            allowed.add("clarify")
        pairs.append((allowed, decision))
    return {
        "cases": len(rows),
        "decided": sum(d != "abstain" for d in decisions),
        "decision_correct": sum(d in g for g, d in pairs),
        "abstentions": decisions.count("abstain"),
        "unrequested_workspace_goals": sum("goal" not in g and d == "goal" for g, d in pairs),
        "missed_workspace_goals_including_abstentions": sum("goal" in g and d not in g for g, d in pairs),
        "unnecessary_clarifications": sum("clarify" not in g and d == "clarify" for g, d in pairs),
    }


def compare(client=None, on_row=None, suite="core"):
    path = {"core": DATA, "fresh": FRESH, "contract": DATA.with_name("intent_interpretation_contract.jsonl"),
            "stability": DATA.with_name("intent_interpretation_stability.jsonl"),
            "grounding": DATA.with_name("intent_interpretation_grounding.jsonl")}[suite]
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    overrides = json.loads(RUBRIC.read_text(encoding="utf-8")) if suite == "core" else {}
    meter = MeteredClient(client) if client is not None else None
    rows = []
    with TemporaryDirectory() as directory:
        root = _make_repo(Path(directory))
        for filename in ("a.py", "b.py", "c.py", "worker.py", "normal.py", "reader.py"):
            (root / filename).touch()
        for case in cases:
            case["expected"].update(overrides.get(case["id"], {}))
            turns = case["turns"]
            session = SessionContext()
            for text in turns:
                old = baseline(text, root, session)
            # Only the last turn is scored. Both arms receive the same user history.
            start = perf_counter()
            result = interpret(turns[-1], tuple(turns[:-1]), meter)
            route = result.reading.suggested_route if result.reading else "abstain"
            new = {**asdict(result), "route": route, "decision": _decision(route),
                   "ms": round((perf_counter() - start) * 1000, 2),
                   "axes": _axes(case["expected"], result.reading),
                   "errors": _errors(case["expected"], result.reading)}
            if result.source == "invalid_model" and meter:
                new["rejected_reply"] = meter.last_content
            row = {**case, "legacy": old, "candidate": new}
            rows.append(row)
            if on_row:
                on_row(row)
    summary = {}
    for group in ("all", *sorted({r["group"] for r in rows})):
        selected = [r for r in rows if group == "all" or r["group"] == group]
        details = [r["candidate"] for r in selected]
        summary[group] = {
            "legacy": _summary(selected, "legacy"), "candidate": _summary(selected, "candidate"),
            "candidate_fields_correct": sum(not d["errors"] for d in details),
            "delivery_correct": sum(d["axes"]["delivery_correct"] for d in details),
            "readiness_correct": sum(d["axes"]["readiness_correct"] for d in details),
            "both_axes_correct": sum(d["axes"]["delivery_correct"] and d["axes"]["readiness_correct"] for d in details),
            "candidate_sources": dict(Counter(d["source"] for d in details)),
            "candidate_field_errors": dict(Counter(err for d in details for err in d["errors"])),
        }
    shared = [r for r in rows if r["candidate"]["reading"] is not None]
    paired = {"cases": len(shared), **{arm: _summary(shared, arm)["decision_correct"]
                                      for arm in ("legacy", "candidate")}}
    return {"mode": "semantic_model" if meter else "offline",
            "response_contract": FORMAT["name"], "strict_response_format": bool(meter and meter.supports_responses_schema),
            "dataset_sha256": sha256(path.read_bytes()).hexdigest(), "suite": suite, "rubric_version": 2,
            "rubric_sha256": sha256(RUBRIC.read_bytes()).hexdigest() if overrides else None,
            "decision_correct_on_candidate_decided_subset": paired,
            "planner_calls": meter.calls if meter else 0, "tokens": dict(meter.tokens) if meter else {},
            "summary": summary, "rows": rows}


def replay_rejections(path):
    """Decode the original rejected wire texts; keep the archived grading labels."""
    archive = json.loads(path.read_text(encoding="utf-8"))
    rows = []
    for case in archive["rows"]:
        old = case["candidate"]
        if old["source"] != "invalid_model":
            continue
        row = {"id": case["id"], "original_rejection": old["reason"]}
        try:
            reading = _decode(old["rejected_reply"], case["turns"][-1], case["turns"][:-1])
        except (TypeError, ValueError, KeyError, RecursionError) as exc:
            row.update(accepted=False, reason=str(exc))
        else:
            row.update(accepted=True, reading=asdict(reading), route=reading.suggested_route,
                       errors=_errors(case["expected"], reading))
        rows.append(row)
    return {"mode": "offline_rejected_wire_replay", "archive": path.name,
            "archive_sha256": sha256(path.read_bytes()).hexdigest(), "response_contract": FORMAT["name"],
            "planner_calls": 0, "summary": {"all": {"rejected_before": len(rows),
            "accepted_now": sum(r["accepted"] for r in rows),
            "matches_expected": sum(r.get("errors") == [] for r in rows)}}, "rows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--use-model", action="store_true", help="Allow one semantic request per undecided input")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--suite", choices=("core", "fresh", "contract", "stability", "grounding"), default="core")
    replay = parser.add_mutually_exclusive_group()
    replay.add_argument("--replay-core", type=Path, help="Rescore a core report and overlay only deterministic decisions")
    replay.add_argument("--replay-rejections", type=Path, help="Decode the original rejected model replies offline")
    args = parser.parse_args()
    if (args.replay_core or args.replay_rejections) and (args.use_model or args.suite != "core"):
        parser.error("replay reads the selected archive offline; omit --use-model and --suite")
    client = None
    if args.use_model:
        from dotenv import load_dotenv
        from core.llm_client import LLMClient
        load_dotenv()
        client = LLMClient()
    def progress(row):
        result = row["candidate"]
        print(f"{row['id']}  {result['source']}  {result['route']}  {result['ms']} ms", flush=True)

    if args.replay_core:
        report = replay_core(args.replay_core)
    elif args.replay_rejections:
        report = replay_rejections(args.replay_rejections)
    else:
        report = compare(client, on_row=progress if client else None, suite=args.suite)
    if client is not None:
        report.update(provider=client.config.default_provider, model=client.config.default_model)
    print(json.dumps(report["summary"]["all"], indent=2, ensure_ascii=False))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
