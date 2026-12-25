"""Inspect the offline resolver on independent user requests sharing the same issue summary."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.contracts import scope_for
from evals.legacy_goal_fixtures import Goal, SessionContext, resolve_goal
from evals.legacy_intent_baseline import classify


DATA = Path(__file__).with_name("data") / "intent_request_pairs.json"


def inspect_request(text, root, probes):
    cascade = classify(text)
    result = resolve_goal(text, cwd=root, cascade_result=cascade, session=SessionContext(), transport="eval")
    steps = []
    if isinstance(result, Goal):
        for task in result.spec.plan.tasks:
            scope = scope_for(result.spec, task)
            steps.append({"workflow": task.workflow, "writes": {
                name: scope.permits(path, write=True) for name, path in probes.items()
            }})
    return {"decision": type(result).__name__.lower(), "reason": result.reason, "action_signal": cascade.signals.action,
            "trail": cascade.trail, "steps": steps,
            "acceptance": result.spec.acceptance if isinstance(result, Goal) else None}


def evaluate(dataset):
    rows = []
    for issue in dataset["issues"]:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / ".git").mkdir()
            (root / "pytest.ini").touch()
            probes = {name: root / issue[name] for name in ("source", "new_test")}
            for path in probes.values():
                path.parent.mkdir(parents=True, exist_ok=True)
            probes["source"].touch()
            for request in issue["requests"]:
                text = "\n\n".join(filter(None, (issue["context"], request["text"])))
                actual = inspect_request(text, root, probes)
                expected = dataset["expectations"][request["expect"]]
                workflows = {s["workflow"] for s in actual["steps"]}
                if actual["decision"] == "chat" and actual["reason"] == "test_request":
                    workflows.add("verification")  # The CLI also routes test execution via a read-only chat.
                if expected["workflows"] and "verification" not in expected["workflows"]:
                    workflows.discard("verification")  # A trailing verification step is compatible with delivery.
                writes = {name: any(s["writes"][name] for s in actual["steps"]) for name in probes}
                matches = {"decision": actual["decision"] in expected["decisions"],
                           "workflows": workflows == set(expected["workflows"]),
                           "write_probes": all(writes[name] == allowed for name, allowed in expected["write_probes"].items())}
                rows.append({"issue": issue["id"], "text": text, "expect": request["expect"],
                             "actual": actual, "matches": matches})
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    rows = evaluate(json.loads(DATA.read_text(encoding="utf-8")))
    summary = {"cases": len(rows), "decision_matched": sum(row["matches"]["decision"] for row in rows),
               "all_checked_fields_matched": sum(all(row["matches"].values()) for row in rows)}
    print(json.dumps(summary))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2)
                               + "\n", encoding="utf-8")
