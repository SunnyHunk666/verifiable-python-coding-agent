"""Attempt denominators, repeated-task stability and observed token/time costs."""
from collections import Counter
import math
from statistics import mean, median


def _distribution(values):
    if not values:
        return {"observed": 0, "sum": None, "mean": None, "median": None, "p95": None}
    values = sorted(values)
    return {"observed": len(values), "sum": round(sum(values), 3), "mean": round(mean(values), 3),
            "median": round(median(values), 3), "p95": round(values[math.ceil(.95 * len(values)) - 1], 3)}


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def cost_summary(rows):
    incoming, outgoing, times = [], [], []
    partial = missing = 0
    for row in rows:
        tokens = row["agent"].get("tokens")
        if isinstance(tokens, (list, tuple)) and len(tokens) == 2 and all(_number(t) for t in tokens):
            incoming.append(tokens[0])
            outgoing.append(tokens[1])
            partial += not row["agent"].get("tokens_complete", False)
        else:
            missing += 1
        elapsed = row.get("agent_wall_seconds", row.get("elapsed_seconds"))
        if _number(elapsed):
            times.append(elapsed)
    return {"input_tokens": _distribution(incoming), "output_tokens": _distribution(outgoing),
            "agent_wall_seconds": _distribution(times), "tokens_missing_attempts": missing,
            "tokens_partial_attempts": partial, "all_tokens_complete": bool(rows) and missing == partial == 0,
            "currency_cost": None,
            "note": "Observed usage includes failed attempts. Missing/partial usage is not zero cost; no provider pricing assumed."}


def summarize_context_ab(rows, cases, repeats, suite, *, complete, manifest):
    """Keep each arm's denominators separate and pair only matching attempts."""
    arms = {}
    by_identity = {}
    for arm in ("control", "preload"):
        selected = [row for row in rows if row["arm"] == arm]
        by_identity[arm] = {(row["id"], row["repeat_index"]): row for row in selected}
        report = summarize(selected, cases, repeats, suite, complete=complete, manifest=manifest)
        first_writes = [row["first_write"] for row in selected if row.get("first_write")]
        report["first_write"] = {
            "observed": len(first_writes), "unobserved": len(selected) - len(first_writes),
            "seconds": _distribution([item["seconds"] for item in first_writes]),
            "requests": _distribution([item["requests"] for item in first_writes if _number(item["requests"])]),
        }
        requests = [row["agent"]["requests"] for row in selected if row["agent"].get("requests")]
        report["model_requests"] = {
            "started": _distribution([item["started"] for item in requests]),
            "completed_seconds": _distribution([item["completed_request_seconds"] for item in requests]),
            "unfinished": sum(len(item["in_flight"]) for item in requests),
        }
        arms[arm] = report
    pairs = []
    for identity in sorted(by_identity["control"].keys() & by_identity["preload"].keys()):
        control, preload = (by_identity[arm][identity] for arm in ("control", "preload"))
        first_control, first_preload = control.get("first_write"), preload.get("first_write")
        comparable = control["eligible_for_capability_metrics"] and preload["eligible_for_capability_metrics"]
        pairs.append({"id": identity[0], "repeat_index": identity[1], "comparable": comparable,
                      "joint_success": {row["arm"]: row["artifact_passed"] and row["workflow_done"]
                                        for row in (control, preload)},
                      "first_write_seconds_preload_minus_control": round(first_preload["seconds"] - first_control["seconds"], 3)
                      if comparable and first_control and first_preload else None,
                      "first_write_requests_preload_minus_control": first_preload["requests"] - first_control["requests"]
                      if comparable and first_control and first_preload
                      and _number(first_control["requests"]) and _number(first_preload["requests"]) else None})
    return {"schema_version": 3, "suite": suite, "experiment": "initial_public_context", "complete": complete,
            "manifest": manifest, "repeats": repeats, "scheduled_attempts": len(cases) * repeats * 2,
            "completed_attempts": len(rows), "arms": arms, "pairs": pairs, "cost": cost_summary(rows),
            "tasks": list(rows)}


def summarize(rows, cases, repeats, suite, *, complete, manifest):
    if type(repeats) is not int or repeats < 1:
        raise ValueError("repeats must be a positive integer")
    expected = {c.id: c for c in cases}
    identities = [(r["id"], r.get("repeat_index", 1)) for r in rows]
    if len(set(identities)) != len(identities):
        raise ValueError("duplicate case/repeat would bias metrics")
    for row in rows:
        if row["id"] not in expected or row["kind"] != expected[row["id"]].kind or not 1 <= row.get("repeat_index", 1) <= repeats:
            raise ValueError("attempt does not belong to the scheduled suite")
    per_task = []
    for case in cases:
        attempts = [r for r in rows if r["id"] == case.id]
        valid = [r for r in attempts if r["eligible_for_capability_metrics"]]
        successes = sum(r["artifact_passed"] and r["workflow_done"] for r in valid)
        repeated = repeats >= 2 and len(valid) == repeats and len(attempts) == repeats
        per_task.append({"id": case.id, "kind": case.kind, "scheduled": repeats, "attempted": len(attempts),
                         "evaluated": len(valid), "joint_passed": successes,
                         "success_frequency": successes / len(valid) if valid else None,
                         "at_least_one_pass": successes > 0,
                         "all_repeats_passed": successes == repeats if repeated else None,
                         "cost": cost_summary(attempts)})
    by_kind = {}
    for kind in sorted({c.kind for c in cases}):
        attempted = [r for r in rows if r["kind"] == kind]
        valid = [r for r in attempted if r["eligible_for_capability_metrics"]]
        artifact = sum(r["artifact_passed"] for r in valid)
        done = sum(r["workflow_done"] for r in valid)
        joint = sum(r["artifact_passed"] and r["workflow_done"] for r in valid)
        tasks = [t for t in per_task if t["kind"] == kind]
        repeated = [t for t in tasks if t["all_repeats_passed"] is not None]
        stable = sum(t["all_repeats_passed"] for t in repeated)
        plans = [r["plan_diagnostic"]["matches"] for r in attempted
                 if r.get("plan_diagnostic", {}).get("matches") is not None]
        by_kind[kind] = {"passed": artifact, "artifact_passed": artifact, "workflow_done": done,
                         "joint_passed": joint, "joint_success_rate": joint / len(valid) if valid else None,
                         "budget_exhausted": sum(r["budget_exhausted"] for r in attempted),
                         "evaluated": len(valid), "attempted": len(attempted), "scheduled": len(tasks) * repeats,
                         "environment_blocked": sum(r["agent"]["outcome"] == "environment_blocked" for r in attempted),
                         "measurement_errors": sum(r.get("measurement_error", False) for r in attempted),
                         "stable_tasks": stable, "stability_evaluated_tasks": len(repeated),
                         "stability_unknown_tasks": len(tasks) - len(repeated),
                         "stable_task_rate": stable / len(repeated) if repeated else None,
                         "plan_diagnostic": {"evaluated": len(plans), "matched": sum(plans),
                                             "match_rate": sum(plans) / len(plans) if plans else None},
                         "outcomes": dict(Counter(r["agent"]["outcome"] for r in attempted)), "cost": cost_summary(attempted)}
    from evals.experiment_metrics import summarize_attempts
    scheduled = len(cases) * repeats
    if complete and len(rows) != scheduled:
        raise ValueError("a completed measurement must contain every scheduled attempt")
    return {"schema_version": 3, "suite": suite, "suite_version": 1, "pilot": suite == "pilot",
            "manifest": manifest, "complete": complete, "repeats": repeats, "scheduled_attempts": scheduled,
            "completed_attempts": len(rows), "by_kind": by_kind, "per_task": per_task,
            "p0": summarize_attempts(rows),
            "cost": cost_summary(rows),
            "cost_all_scheduled_attempts_accounted_for": complete and len(rows) == scheduled and cost_summary(rows)["all_tokens_complete"],
            "tasks": list(rows),
            "limits": ["Authored synthetic module tasks, not real-repository generalization evidence",
                       "Repeated attempts for one task are correlated; report empirical frequencies, not independent-sample confidence claims",
                       "Stable task rate requires at least two repeats and every scheduled attempt eligible; unknown tasks are reported separately",
                       "Intent uses the rule stand-in; classification efficacy requires a separate experiment",
                       "Tool workspace boundaries are not OS isolation; mutation detection uses fixed authored defects"]}
