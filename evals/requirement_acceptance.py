"""Score explicit behavior requirements, their target bindings, and ordered plans."""
from collections import Counter
from pathlib import Path
import json
from intent.interpretation import Operand


DATA = Path(__file__).with_name("data") / "web_intent_requirements.jsonl"
REPEAT = {f"requirements-{n:02d}" for n in (2, 5, 7, 10, 12, 15, 18, 21, 24, 29)}


def cases():
    return list(map(json.loads, DATA.read_text(encoding="utf-8").splitlines()))


def _reading_claims(reading):
    entries = []
    for action in (reading or {}).get("actions", ()):
        for target in action["targets"] or [{}]:
            owner = target.get("file", "")
            path = Operand(**target).path if target else ""
            symbol = target.get("value", "") if owner else ""
            for requirement in action.get("requirements", ()):
                entries.append({"kind": action["kind"]["value"], "file": path, "symbol": symbol,
                                "value": requirement["value"], "quote": requirement["quote"]})
    return entries


def _plan_claims(tasks):
    entries = []
    for task in tasks:
        kind = {"bugfix": "modify", "feature": task["operation"], "test_generation": "write_tests",
                "verification": "run_tests", "analysis": "inspect"}.get(task["workflow"])
        for requirement in task.get("requirements", ()):
            entries.append({"kind": kind, "file": task["target_file"], "symbol": requirement["target_symbol"],
                            "value": requirement["value"], "quote": requirement["quote"]})
    return entries


def _matches_content(expected, entry):
    return (entry["kind"] == expected["kind"] and
            all(part.casefold() in entry["value"].casefold() for part in expected["contains"]))


def _matches_target(expected, entry):
    return entry["file"] == expected["file"] and (
        "symbol" not in expected or expected["symbol"] == entry["symbol"])


def match_requirements(expected, actual):
    """Require distinct claims for distinct requirements on the same target."""
    actual = list({tuple(entry.items()): entry for entry in actual}.values())
    candidates = [[i for i, e in enumerate(actual) if _matches_content(r, e) and _matches_target(r, e)]
                  for r in expected]
    assigned = {}

    def assign(index, visited):
        for candidate in candidates[index]:
            if candidate in visited:
                continue
            visited.add(candidate)
            if candidate not in assigned or assign(assigned[candidate], visited):
                assigned[candidate] = index
                return True
        return False

    for index in range(len(expected)):
        assign(index, set())
    matched = set(assigned.values())
    wrong_targets = []
    for entry in actual:
        relevant = [r for r in expected if _matches_content(r, entry)]
        if relevant and not any(_matches_target(r, entry) for r in relevant):
            wrong_targets.append(entry)
    return {"expected": len(expected), "matched": len(matched),
            "missing": [r for i, r in enumerate(expected) if i not in matched],
            "wrong_targets": wrong_targets}


def score_requirements(expected, response):
    reading = response["interpretation"]["reading"]
    decision = response["decision"]
    spec = decision.get("spec", {})
    tasks = spec.get("plan", {}).get("tasks", [])
    want = expected.get("requirements", [])
    parsed = match_requirements(want, _reading_claims(reading))
    planned = match_requirements(want, _plan_claims(tasks))
    errors = []
    if parsed["missing"]:
        errors.append("reading_requirements_missing")
    if parsed["wrong_targets"]:
        errors.append("reading_requirements_wrong_target")
    if expected["route"] == "workspace_change":
        if planned["missing"]:
            errors.append("plan_requirements_missing")
        if planned["wrong_targets"]:
            errors.append("plan_requirements_wrong_target")
        actual_plan = [("implementation" if t["workflow"] in ("feature", "bugfix") else t["workflow"],
                        t["target_file"]) for t in tasks]
        wanted = expected["plan"]
        if (len(actual_plan) != len(wanted) or any(
                aw != ew or (ef != "*" and af != ef)
                for (aw, af), (ew, ef) in zip(actual_plan, wanted))):
            errors.append("wrong_step_sequence")
        if any(t["depends_on"] != ([i - 1] if i else []) for i, t in enumerate(tasks)):
            errors.append("wrong_dependencies")
        if "commit_policy" in expected and spec.get("commit_policy") != expected["commit_policy"]:
            errors.append("wrong_commit_policy")
    for constraint in expected.get("constraints", []):
        if not any(constraint in c["value"] for c in (reading or {}).get("constraints", [])):
            errors.append("missing_reading_constraint")
        if tasks and any(not any(constraint in c for c in task["constraints"])
                         for task in tasks if task["action"] in ("fix", "write")):
            errors.append("missing_task_constraint")
    observed_references = {r.get("file") or r["value"] for a in (reading or {}).get("actions", [])
                           for r in a["references"]}
    if set(expected.get("references", ())) - observed_references:
        errors.append("missing_reading_reference")
    return {"errors": sorted(set(errors)), "reading": parsed, "plan": planned,
            "actual_steps": tasks}


def summarize(rows):
    scored = [r for r in rows if "requirement_grade" in r]
    totals = Counter()
    for row in scored:
        for stage in ("reading", "plan"):
            if stage == "plan" and row["expected"]["route"] != "workspace_change":
                continue
            grade = row["requirement_grade"][stage]
            totals[f"{stage}_expected"] += grade["expected"]
            totals[f"{stage}_matched"] += grade["matched"]
    return dict(totals)
