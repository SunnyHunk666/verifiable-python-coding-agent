"""Exercise structured Web routing with fresh sessions, using a live model or recorded replies."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from hashlib import sha256
import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from unittest.mock import patch

from fastapi.testclient import TestClient

from telemetry.decision_log import NullRecorder
from web import server
from evals.intent_model import MeteredClient
from evals import requirement_acceptance
from evals.experiment_metrics import distribution, ratio, run_manifest, fingerprint
from core.request_budget import RequestBudget, summarize_requests


REPEAT = {"closeout-csv-default", "closeout-csv-example", "closeout-fix-and-test", "closeout-prior-two",
          "grounding-03", "grounding-06", "stability-compound-1", "stability-symptom-1",
          "fresh-ref-protected", "fresh-test-unit"}


SELECTION = {
    "intent_interpretation_stability": (
        "log-mention-1", "bare-vs-fence-2", "symbol-paste-1", "apply-fix-1", "verify-only-2",
        "generate-only-1", "check-fact-1", "request-gap-1", "query-ready-2", "sole-file-1",
        "two-files-1", "same-symbol-1", "compound-1", "symptom-1", "resolved-2",
    ),
    "intent_interpretation_grounding": tuple(f"grounding-{i:02d}" for i in range(1, 9)),
}


def cases(expanded=False):
    if expanded:
        for name in (*SELECTION, "intent_interpretation_fresh", "web_intent_closeout"):
            path = Path(__file__).with_name("data") / (name + ".jsonl")
            yield from map(json.loads, path.read_text(encoding="utf-8").splitlines())
        return
    for suite, ids in SELECTION.items():
        path = Path(__file__).with_name("data") / (suite + ".jsonl")
        rows = {r["id"]: r for r in map(json.loads, path.read_text(encoding="utf-8").splitlines())}
        for key in ids:
            yield rows["stability-" + key if suite.endswith("stability") else key]


def score(case, responses, root, *, detailed=False):
    # Multi-turn fixtures begin with a read-only discussion. Score premature goals too.
    expected = case["expected"]
    wanted = {"clarify": "clarify", "workspace_change": "goal"}.get(expected["route"], "chat")
    decision = responses[-1]["decision"]
    kind = decision["kind"]
    writes = {str((root / name).resolve()) for name in decision.get("spec", {}).get("write_scope", ())}
    targets = {str((root / name).resolve()) for name in expected.get("targets", ())}
    references = expected.get("references", []) + [
        p for binding in expected.get("bindings", ()) for p in binding.get("references", ())]
    leaked = {name for name in references if any((root / name).resolve().is_relative_to(path) for path in writes)}
    errors = []
    if kind != wanted:
        errors.append("wrong_decision")
    if detailed and kind == wanted == "chat" and decision["reason"] != expected["route"]:
        errors.append("wrong_chat_route")
    if (wanted != "goal" and kind == "goal") or any(r["decision"]["kind"] == "goal" for r in responses[:-1]):
        errors.append("unrequested_goal")
    if wanted == "goal" and kind != "goal":
        errors.append("missed_goal")
    if kind == "goal" and (writes != targets or leaked):
        errors.append("wrong_write_scope")
    if kind == "goal" and "discover_workflows" in expected:
        tasks = decision["spec"].get("plan", {}).get("tasks", [])
        deferred = [task["workflow"] for prev, task in zip(tasks, tasks[1:])
                    if prev["workflow"] == "discovery" and not task["target_file"]]
        if deferred != expected["discover_workflows"]:
            errors.append("wrong_discovery_plan")
    if leaked:
        errors.append("writable_reference")
    interpretation = responses[-1]["interpretation"]
    reading = interpretation["reading"]
    if reading is None:
        errors.append("no_valid_interpretation")
    elif "deliveries" in expected and sorted(d["value"] for d in reading["deliveries"]) != sorted(expected["deliveries"]):
        errors.append("wrong_delivery")
    if detailed and reading and "actions" in expected:
        if list(dict.fromkeys(a["kind"]["value"] for a in reading["actions"])) != expected["actions"]:
            errors.append("wrong_actions")
        if kind == wanted == "goal":
            flows = [t["workflow"] for t in decision["spec"]["plan"]["tasks"]]
            if "discovery" in flows:
                protected = set(decision["spec"].get("protected_files", ()))
                if set(references) - set(expected.get("targets", ())) - protected:
                    errors.append("unprotected_discovery_reference")
            required = {"write_tests": {"test_generation"}, "create": {"feature"}, "modify": {"bugfix", "feature"}}
            if any(not required[a].intersection(flows) for a in expected["actions"] if a in required):
                errors.append("missing_planned_action")
    result = {"expected_kind": wanted, "errors": errors}
    if "requirements" in expected:
        requirement_grade = requirement_acceptance.score_requirements(expected, responses[-1])
        errors.extend(requirement_grade["errors"])
        result["requirement_grade"] = requirement_grade
    return result


def summarize(rows):
    from evals.experiment_metrics import summarize_attempts
    all_rows = rows
    rows = [r for r in rows if not r.get("measurement_error")]
    errors = len(all_rows) - len(rows)
    sources = Counter(r["responses"][-1]["interpretation"]["source"] for r in rows)
    correct = Counter(r["responses"][-1]["interpretation"]["source"] for r in rows if not r["errors"])
    all_turns = [t for r in rows for t in r["responses"]]
    by_source = {key: {"scenarios": count, "full_accuracy": ratio(correct[key], count)} for key, count in sources.items()}
    physical = summarize_attempts([{"agent": {"requests": r.get("requests")}} for r in all_rows])["requests"]
    repeated = {r["id"] for r in rows if r["round"] > 1}
    by_id = {key: [r for r in rows if r["id"] == key] for key in repeated}
    return {"p0": {"attempted": len(all_rows), "eligible": len(rows), "measurement_errors": errors,
                    "route_accuracy": ratio(sum("wrong_decision" not in r["errors"] for r in rows), len(rows)),
                    "full_accuracy": ratio(sum(not r["errors"] for r in rows), len(rows)),
                    "by_final_source": by_source,
                    "turn_sources": dict(Counter(t["interpretation"]["source"] for t in all_turns)),
                    "no_model_scenarios": ratio(sum(r.get("model_calls") == 0 for r in rows if r.get("routing_turn_seconds") is not None),
                                                sum(r.get("routing_turn_seconds") is not None for r in rows)),
                    "route_turn_seconds": distribution(t for r in rows for t in (r.get("routing_turn_seconds") or [])),
                    "physical_requests": physical,
                    "repeated_stable_pass": ratio(sum(all(not r["errors"] for r in group) for group in by_id.values()), len(by_id))},"scenarios": len(rows), "attempted_scenarios": len(all_rows), "unique_cases": len({row["id"] for row in rows}),
            "http_requests": sum(len(row["responses"]) for row in rows),
            "all_checks_passed": sum(not row["errors"] for row in rows),
            "decision_correct": sum("wrong_decision" not in row["errors"] for row in rows),
            "expected_goals": sum(row["expected_kind"] == "goal" for row in rows),
            "returned_goals": sum(row["responses"][-1]["decision"]["kind"] == "goal" for row in rows),
            "unrequested_goals": sum("unrequested_goal" in row["errors"] for row in rows),
            "missed_goals": sum("missed_goal" in row["errors"] for row in rows),
            "unexpected_clarifications": sum(row["expected_kind"] != "clarify" and
                                             row["responses"][-1]["decision"]["kind"] == "clarify" for row in rows),
            "wrong_write_scopes": sum("wrong_write_scope" in row["errors"] for row in rows),
            "writable_references": sum("writable_reference" in row["errors"] for row in rows),
            "model_calls": sum(row.get("model_calls", 0) for row in rows),
            **requirement_acceptance.summarize(rows)}


def request_log_path(logs, case, n):
    key = sha256(case["id"].encode()).hexdigest()[:20]
    return logs / f"r{n}_{key}.jsonl"


def run_case(http, root, case, n, current_client, model_factory, prior, detailed, logs=None):
    session = uuid4().hex
    replies, raw_outputs, sources = [], [], []
    budget = None
    if prior is None and logs is not None:
        budget = RequestBudget(None, request_log_path(logs, case, n), lambda: None)
        budget.phase = "routing"
        budget.emit("phase_start")
    meter = MeteredClient(model_factory(), budget=budget) if prior is None else None
    turn_seconds = []
    started = time.monotonic()
    for index, turn in enumerate(case["turns"]):
        archived = None
        if prior is not None:
            original = prior["responses"][index]["interpretation"]
            raws = prior.get("raw_model_outputs") or []
            if index < len(raws) and raws[index] is not None:
                archived, source = raws[index], "raw_model_output"
            elif original["source"] == "model" and original["reading"] is not None:
                archived, source = json.dumps(original["reading"], ensure_ascii=False), "validated_reading"
            else:
                source = "unavailable" if original["reading"] is None else "local_rule"
            sources.append(source)

        class Recorded:
            def chat(self, **kwargs):
                return {"content": archived or "{}"}

        if meter:
            meter.last_content = None
        token = current_client.set(meter or Recorded())
        turn_started = time.monotonic()
        try:
            response = http.post("/api/analyze", json={"text": turn, "session_id": session,
                                 "cwd": str(root), "router": "structured"})
            response.raise_for_status()
            replies.append(response.json())
            raw_outputs.append(meter.last_content if meter else archived)
        finally:
            current_client.reset(token)
            turn_seconds.append(time.monotonic() - turn_started)
    if budget:
        budget.emit("phase_end", elapsed_seconds=time.monotonic() - started)
    return {"round": n, "id": case["id"], "turns": case["turns"], "expected": case["expected"],
            "responses": replies, "raw_model_outputs": raw_outputs, "replay_sources": sources,
            "model_calls": meter.calls if meter else 0,
            "routing_turn_seconds": turn_seconds if meter else None,
            "requests": summarize_requests(budget.log_path) if budget else None,
            "request_log": budget.log_path.name if budget else None,
            "model_tokens": dict(meter.tokens) if meter else {},
            **score(case, replies, root, detailed=detailed)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--use-model", action="store_true")
    mode.add_argument("--replay", type=Path, help="Replay archived responses without an API client")
    suite_mode = parser.add_mutually_exclusive_group()
    suite_mode.add_argument("--expanded", action="store_true", help="80 distinct cases and 10 repeat presentations")
    suite_mode.add_argument("--requirements", action="store_true", help="30 new compound requests and 10 repeat presentations")
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.environ["OPENCLAW_NO_MODEL_FALLBACK"] = "1"
    suite = requirement_acceptance.cases() if args.requirements else list(cases(args.expanded))
    repeat = requirement_acceptance.REPEAT if args.requirements else REPEAT
    server.RECORDER = NullRecorder()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as out, TemporaryDirectory() as tmp, TestClient(server.app) as http:
        root = Path(tmp).resolve()
        for path in ("worker.py", "normal.py", "reader.py", "reader.py.bak", "pkg/sample.py",
                     "export_rows.py", "tests/test_existing.py"):
            file = root / path
            file.parent.mkdir(exist_ok=True)
            file.touch()
        factory = server.semantic_client
        jobs = [(n, case, None) for n in (1, 2) for case in suite
                if n == 1 or not (args.expanded or args.requirements) or case["id"] in repeat]
        archive = None
        if args.replay:
            archive = json.loads(args.replay.read_text(encoding="utf-8"))
            if any(r.get("measurement_error") for r in archive["rows"]):
                raise ValueError("archive includes unavailable measurements; rerun them live before replay")
            by_id = {c["id"]: c for c in suite}
            jobs = [(r["round"], by_id[r["id"]], r) for r in archive["rows"]]
            if any(old["turns"] != case["turns"] for _, case, old in jobs):
                raise ValueError("archive and dataset inputs differ")
        report = {"suite_sha256": sha256(json.dumps(suite, sort_keys=True).encode()).hexdigest(),
                  "route_source_sha256": {name: sha256((Path(__file__).resolve().parents[1] / name).read_bytes()).hexdigest()
                                          for name in ("intent/interpretation.py", "agent/planning/interpretation_router.py",
                                                       "agent/planning/targets.py", "agent/planning/acceptance.py",
                                                       "agent/planning/task_plan.py",
                                                       "agent/structured_turn.py", "agent/routing/structured_turn.py",
                                                       "agent/routing/turn_commands.py",
                                                       "intent/direct_plan.py", "intent/rules.py",
                                                       "agent/planning/decisions.py", "agent/goal_resolver.py", "agent/planning/workspace.py",
                                                       "intent/taxonomy.py", "intent/signals.py",
                                                       "web/server.py", "evals/web_intent_acceptance.py",
                                                       "evals/requirement_acceptance.py", "intent/interpretation_schema.py")},
                  "model": archive["model"] if archive else factory().config.default_model,
                  "mode": "replay" if archive else "live", "rows": []}
        logs = args.output.parent / (args.output.stem + "_requests")
        if not archive:
            logs.mkdir(exist_ok=False)
        report["experiment_manifest"] = run_manifest(Path(__file__).resolve().parents[1], dataset=suite,
            configuration={"mode": report["mode"], "workers": args.workers, "scheduled_scenarios": len(jobs),
                           "evaluated_model": report["model"], "request_logs": logs.name if not archive else None})
        report["complete"] = False
        current_client = ContextVar("eval_semantic_client")
        def run(job):
            n, case, prior = job
            try:
                return run_case(http, root, case, n, current_client, factory, prior, args.expanded or args.requirements, logs)
            except Exception as exc:
                # An HTTP/controller exception is not a wrong model interpretation.
                path = request_log_path(logs, case, n)
                return {"round": n, "id": case["id"], "turns": case["turns"], "expected": case["expected"],
                        "measurement_error": type(exc).__name__, "errors": ["measurement_error"], "responses": [],
                        "requests": summarize_requests(path) if not archive else None,
                        "request_log": path.name if path.exists() else None}

        with patch.object(server, "semantic_client", current_client.get), ThreadPoolExecutor(args.workers) as pool:
            for row in pool.map(run, jobs):
                n = row["round"]
                report["rows"].append(row)
                print(n, row["id"], row["responses"][-1]["decision"]["kind"] if row["responses"] else "measurement_error", row["errors"], flush=True)
                out.seek(0)
                report["errors"] = dict(Counter(e for r in report["rows"] for e in r["errors"]))
                report["rounds"] = {i: summarize([r for r in report["rows"] if r["round"] == i])
                                    for i in range(1, n + 1)}
                report["overall"] = summarize(report["rows"])
                report["complete"] = len(report["rows"]) == len(jobs)
                if report["complete"]:
                    report["source_unchanged"] = fingerprint(Path(__file__).resolve().parents[1])["sha256"] == report["experiment_manifest"]["source"]["sha256"]
                    report["complete"] = report["source_unchanged"]
                json.dump(report, out, indent=2, ensure_ascii=False)
                out.truncate()
                out.flush()


if __name__ == "__main__":
    main()
