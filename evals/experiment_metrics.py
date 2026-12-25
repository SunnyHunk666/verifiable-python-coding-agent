"""Versioned, read-only experiment statistics, shared by all evaluation entrances.

Do not infer a correct answer from an agent receipt. Independent grades and
runtime evidence are separate. Missing/partial observations are explicit.
"""
from collections import Counter
from hashlib import sha256
import json
import math
import os
from pathlib import Path
from statistics import median

SCHEMA_VERSION = 1


def ratio(n, d):
    return {"numerator": n, "denominator": d, "rate": n / d if d else None}


def distribution(values):
    v = sorted(x for x in values if type(x) in (int, float) and math.isfinite(x) and x >= 0)
    return {"observed": len(v), "sum": sum(v) if v else None, "p50": median(v) if v else None,
            "p95": v[math.ceil(.95 * len(v))-1] if v else None}


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def fingerprint(root):
    root = Path(root)
    files = [root / "config.yaml"]
    for folder in ("agent", "core", "tools", "memory", "intent", "telemetry", "web", "evals"):
        for directory, dirs, names in os.walk(root / folder):
            dirs[:] = [d for d in dirs if d not in {
                "reports", "generated", "local_run", "__pycache__", ".git", ".venv",
                "_scratch", "_work", "out", "fixtures", "tests",
            }]
            files.extend(Path(directory) / name for name in names
                         if name.endswith(".py"))
    hashes = {p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
              for p in sorted(set(files)) if p.is_file()}
    return {"sha256": sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(), "files": hashes}


def run_manifest(root, *, dataset, configuration):
    import os
    from evals.dev_acceptance.agent_source import git_source_state
    from evals.dev_acceptance.catalog import execution_environment
    from dotenv import load_dotenv
    from core.llm_config import get_config
    load_dotenv(Path(root) / ".env", override=False)
    flags = ("OPENCLAW_TOOL_PROFILE", "OPENCLAW_CODING_WORKFLOW", "OPENCLAW_TEST_QUALITY",
             "OPENCLAW_COMPLETION_NUDGE", "OPENCLAW_NO_MODEL_FALLBACK", "OPENCLAW_DISABLE_FALLBACK", "OPENCLAW_AUTO_COMMIT")
    cfg = get_config(reload=True)
    provider, model = cfg.resolve_tier("primary")
    return {"schema_version": SCHEMA_VERSION, "source": fingerprint(root), "git": git_source_state(root),
            "dataset_sha256": sha256(json.dumps(dataset, sort_keys=True, ensure_ascii=True).encode()).hexdigest(),
            "environment": execution_environment(), "model": model, "provider_kind": provider.kind,
            "flags": {key: os.environ.get(key) for key in flags}, "configuration": configuration}


def attempt_observations(folder, agent):
    """Count events once; latest evidence is not proof for the final revision."""
    trace = read_json(folder / "trace.json")
    result = {"trace_available": isinstance(trace, list), "tool_events": {}, "step_rejections": {},
              "gate_statuses": {}, "automatic_gate_statuses": {}, "verification_reuse": None,
              "reopened_events": None, "test_quality_seconds": None, "tool_seconds": None,
              "historical_evidence": {}, "final_evidence": {}, "accepted_steps": None,
              "planned_steps": None, "first_write": read_json(folder / "first_write.json"),
              "first_verification": read_json(folder / "first_verification.json"),
              "route": read_json(folder / "route.json")}
    plan = (agent.get("settings") or {}).get("plan", {}).get("tasks")
    progress = agent.get("plan_progress") or {}
    if isinstance(plan, list):
        result["planned_steps"] = len(plan)
        result["accepted_steps"] = len(set(progress["completed"])) if isinstance(progress.get("completed"), list) else None
        result["test_steps"] = sum(t.get("workflow") == "test_generation" for t in plan)
        if (agent.get("settings") or {}).get("intent") == "web_structured" and (agent.get("settings") or {}).get("acceptance", "tests") == "tests":
            subjects = [t["test_subjects"] for t in plan if isinstance(t.get("test_subjects"), list)]
            result["pair_applicable_steps"] = sum(any(s.get("related_steps") for s in group) for group in subjects)
            result["quality_applicable_steps"] = sum(not any(s.get("related_steps") for s in group) for group in subjects)
    final = (agent.get("completion") or {}).get("verification") or {}
    result["final_verification_current"] = final.get("current")
    for key in ("test_delivery", "structured_pairs", "test_quality", "requirements"):
        if isinstance(final.get(key), list):
            result["final_evidence"][key] = final[key]
    if isinstance(final.get("script_runtime"), dict):
        result["script_runtime"] = final["script_runtime"]
    if agent.get("outcome") == "blocked" and isinstance(final.get("test_conflict"), dict):
        result["test_conflict"] = final["test_conflict"]
    # Milestones describe observations, not an inferred delivery or passing
    # verdict. In particular a hard-killed worker may lack a final report.
    requests = agent.get("requests") or {}
    route = result.get("route") or {}
    active = requests.get("in_flight") or []
    conflict = result.get("test_conflict") or {}
    if conflict.get("closeout_cause") == "model_request_failure":
        request_failure = "closed_current_red_after_model_failure"
    elif active and agent.get("outcome") == "timeout":
        request_failure = "transport_in_flight_at_worker_exit"
    elif requests.get("abandoned_requests"):
        request_failure = "caller_abandoned_transport"
    elif requests.get("budget_exhausted"):
        request_failure = "request_budget_exhausted"
    elif route.get("source") == "model_error":
        request_failure = "routing_model_error"
    elif (agent.get("outcome") in ("timeout", "error", "blocked")
          and (requests.get("last_request_end") or {}).get("outcome") == "error"):
        request_failure = "last_model_request_failed"
    else:
        request_failure = None
    verification = result.get("first_verification") or {}
    if (route.get("decision") or {}).get("kind") != "goal" and route:
        milestone = "no_goal"
    elif verification:
        milestone = ("first_verification_passed" if verification.get("passed") is True else
                     "first_verification_failed" if verification.get("passed") is False else "first_verification_observed")
    elif result.get("first_write"):
        milestone = "write_observed"
    else:
        milestone = "no_write_observed" if isinstance(trace, list) else "unobserved"
    result["termination"] = {"outcome": agent.get("outcome"), "request_failure": request_failure,
                             "last_observed_milestone": milestone,
                             "final_completion_observed": isinstance(agent.get("completion"), dict)}
    ledger = agent.get("verification") or {}
    for key in ("structured_pairs", "test_quality", "paired_tests"):
        item = ledger.get(key)
        if key not in result["final_evidence"] and isinstance(item, dict) and isinstance(item.get("rows"), list) and not ledger.get("dirty") and type(item.get("revision")) is int and item.get("revision") == ledger.get("revision") == ledger.get("verified_revision"):
            result["final_evidence"][key] = item["rows"]
    if not isinstance(trace, list):
        return result
    tools, errors, steps, gates, automatic = (Counter() for _ in range(5))
    seen = {}
    reuse, observations, reopened = 0, 0, 0
    hallucinated = loops = 0
    empty_tests = set()
    tool_ms, quality_ms = [], []
    ordinary_ms, paired_ms = [], []
    closeout_events, closeout_tools = Counter(), Counter()
    conflict_events = Counter()
    closeout_ms = []
    for step in trace:
        loops += bool(step.get("loop_level", 0))
        for t in step.get("tool_calls", []):
            tools[t["name"]] += 1
            hallucinated += t.get("exists") is False
            if t.get("is_error"):
                errors[t.get("error_kind") or "unknown"] += 1
            if isinstance(t.get("step_rejection"), dict):
                steps[t["step_rejection"].get("code", "unknown")] += 1
            if isinstance(t.get("completion_gate"), dict):
                gates[t["completion_gate"].get("status", "unknown")] += 1
            reopened += t.get("reopened_step") is not None
            if type(t.get("verification_reused")) is bool:
                observations += 1
                reuse += t["verification_reused"]
            if type(t.get("duration_ms")) in (int, float): tool_ms.append(t["duration_ms"])
            if type(t.get("test_quality_duration_ms")) in (int, float): quality_ms.append(t["test_quality_duration_ms"])
            if type(t.get("ordinary_verification_duration_ms")) in (int, float): ordinary_ms.append(t["ordinary_verification_duration_ms"])
            if type(t.get("paired_verification_duration_ms")) in (int, float): paired_ms.append(t["paired_verification_duration_ms"])
            for key in ("test_delivery", "structured_pairs", "test_quality", "requirement_evidence"):
                if isinstance(t.get(key), list):
                    for item in t[key]:
                        if isinstance(item, dict) and "step_id" in item:
                            seen.setdefault(key, {})[str(item["step_id"])] = item
                            if key == "test_delivery":
                                for file in item.get("files", []):
                                    empty_tests.update((item["step_id"], file.get("file"), fn.get("function")) for fn in file.get("functions", []) if fn.get("status") == "empty_body")
        for ev in step.get("runtime_events", []):
            if ev.get("kind") == "model_failure_closeout":
                closeout_events[ev.get("status", "unknown")] += 1
            elif ev.get("kind") == "model_failure_closeout_tool":
                closeout_tools[ev.get("tool", "unknown")] += 1
                if type(ev.get("duration_ms")) in (int, float): closeout_ms.append(ev["duration_ms"])
            elif ev.get("kind") == "automatic_completion":
                gate = ev.get("completion_gate", {})
                automatic[gate.get("status", "unknown")] += 1
                reopened += gate.get("reopened_step") is not None
            elif ev.get("kind") == "test_conflict_review":
                conflict_events["review"] += 1
            elif ev.get("kind") == "test_conflict_closeout":
                conflict_events[ev.get("status", "unknown")] += 1
    result.update(model_failure_closeout_events=dict(closeout_events), model_failure_closeout_tools=dict(closeout_tools),
                  test_conflict_events=dict(conflict_events),
                  model_failure_closeout_seconds=sum(closeout_ms)/1000 if closeout_ms else None, hallucinated_tools=hallucinated, loop_flagged_steps=loops, observed_empty_test_functions=len(empty_tests), tool_events=dict(tools), tool_errors=dict(errors), step_rejections=dict(steps),
                  gate_statuses=dict(gates), automatic_gate_statuses=dict(automatic), reopened_events=reopened,
                  verification_reuse=ratio(reuse, observations), tool_seconds=sum(tool_ms)/1000 if tool_ms else None,
                  test_quality_seconds=sum(quality_ms)/1000 if quality_ms else None,
                  ordinary_verification_seconds=sum(ordinary_ms)/1000 if ordinary_ms else None,
                  paired_verification_seconds=sum(paired_ms)/1000 if paired_ms else None,
                  historical_evidence={k: list(items.values()) for k, items in seen.items()})
    return result


def summarize_attempts(rows):
    """All attempts in reliability denominator; only valid grades in capability denominator."""
    counts, outcomes, failures, tools, step_reject, gates, auto, delivery, pair = (Counter() for _ in range(9))
    requests, rejected_tasks, repaired_tasks, reuse_n, reuse_d = [], 0, 0, 0, 0
    quality = Counter(); coverage = Counter(); requirements = Counter(); final_delivery = Counter(); trace_count = plan_n = plan_d = 0
    pair_applicable = quality_applicable = reopened = scope_violations = scope_observed = 0
    tool_error = Counter(); request_errors = Counter(); timeout_stages = Counter(); runtime_verdicts = Counter()
    closeout_events, closeout_tools = Counter(), Counter()
    conflict_events, conflict_blockers = Counter(), Counter()
    request_failure_modes, request_failure_milestones = Counter(), Counter()
    scope_rejections = empty_tests = hallucinated = loops = 0
    external_pairs = Counter(); external_mutants = Counter(); final_verify = Counter()
    route_times, execution_times, tool_times, quality_times, first_writes, first_tests, grade_times = ([] for _ in range(7))
    for row in rows:
        a = row.get("agent") or {}; g = row.get("grade") or {}; obs = a.get("observations") or {}
        outcome = a.get("outcome", "unknown"); outcomes[outcome] += 1
        error = bool(row.get("measurement_error") or g.get("measurement_error"))
        request_info = a.get("requests") or {}
        provider_errors = request_info.get("errors", {})
        no_api = (not a.get("tool_calls") and not request_info.get("succeeded") and
                  (any(k in provider_errors for k in ("APIConnectionError", "AuthenticationError", "PermissionDeniedError"))
                   or "provider has no API key" in str(a.get("reason", ""))))
        env_blocked = outcome == "environment_blocked" or no_api
        valid = not error and row.get("eligible_for_capability_metrics", True) and not env_blocked and type(row.get("artifact_passed")) is bool
        done, passed = row.get("workflow_done") is True, row.get("artifact_passed") is True
        if valid:
            counts[("done" if done else "not_done") + ("_passed" if passed else "_failed")] += 1
        else:
            counts["ungraded_or_ineligible"] += 1
        if error: failures["grader_error"] += 1
        elif env_blocked: failures["environment_blocked"] += 1
        elif not valid: failures["ineligible"] += 1
        elif not (done and passed): failures["incorrect_completion" if done else outcome] += 1
        if valid and "has_distinguishing_test" in g:
            witness = g["has_distinguishing_test"]
            external_pairs["yes" if witness is True else "no" if witness is False else "unknown"] += 1
        if valid and type(g.get("mutants_killed")) is int and type(g.get("mutants_total")) is int:
            external_mutants.update({"killed": g["mutants_killed"], "total": g["mutants_total"]})
        if type(obs.get("final_verification_current")) is bool:
            final_verify["current" if obs["final_verification_current"] else "not_current"] += 1
        if isinstance(obs.get("script_runtime"), dict):
            runtime_verdicts[obs["script_runtime"].get("verdict", "unknown")] += 1
        if outcome == "blocked" and isinstance(obs.get("test_conflict"), dict):
            conflict_blockers[obs["test_conflict"].get("trigger", "unknown")] += 1
        termination = obs.get("termination") or {}
        if termination.get("request_failure"):
            request_failure_modes[termination["request_failure"]] += 1
            request_failure_milestones[termination.get("last_observed_milestone", "unobserved")] += 1
        violations = g.get("scope_violations", g.get("violations"))
        if isinstance(violations, list):
            scope_observed += 1; scope_violations += bool(violations)
        pair_applicable += obs.get("pair_applicable_steps", 0)
        quality_applicable += obs.get("quality_applicable_steps", 0)
        if outcome == "timeout":
            active = request_info.get("in_flight", [])
            last = request_info.get("last_event") or {}
            timeout_stages["in_flight:" + str(active[-1].get("phase", "unknown")) if active else str(last.get("phase", "unknown"))] += 1
        if obs.get("trace_available"):
            trace_count += 1
            closeout_events.update(obs.get("model_failure_closeout_events", {}))
            closeout_tools.update(obs.get("model_failure_closeout_tools", {}))
            conflict_events.update(obs.get("test_conflict_events", {}))
            hallucinated += obs.get("hallucinated_tools", 0)
            loops += obs.get("loop_flagged_steps", 0)
            empty_tests += obs.get("observed_empty_test_functions", 0)
            scope_rejections += obs.get("tool_errors", {}).get("mutation_blocked", 0)
            reopened += obs.get("reopened_events", 0) or 0
            tool_error.update(obs.get("tool_errors", {}))
            tools.update(obs.get("tool_events", {})); step_reject.update(obs.get("step_rejections", {}))
            gates.update(obs.get("gate_statuses", {})); auto.update(obs.get("automatic_gate_statuses", {}))
            rejected = bool(obs.get("step_rejections") or obs.get("gate_statuses", {}).get("rejected") or obs.get("automatic_gate_statuses", {}).get("rejected"))
            rejected_tasks += rejected and valid; repaired_tasks += rejected and valid and done and passed
            r = obs.get("verification_reuse") or {}; reuse_n += r.get("numerator", 0); reuse_d += r.get("denominator", 0)
            for item in obs.get("historical_evidence", {}).get("test_delivery", []):
                delivery[item.get("status", "unknown")] += 1
                for file in item.get("files", []):
                    for fn in file.get("functions", []): delivery["function:" + fn.get("status", "unknown")] += 1
        if isinstance(obs.get("accepted_steps"), int) and isinstance(obs.get("planned_steps"), int):
            plan_n += obs["accepted_steps"]; plan_d += obs["planned_steps"]
        for item in obs.get("final_evidence", {}).get("requirements", []): requirements[item.get("status", "unknown")] += 1
        for item in obs.get("final_evidence", {}).get("test_delivery", []): final_delivery[item.get("status", "unknown")] += 1
        for item in obs.get("final_evidence", {}).get("structured_pairs", []): pair[item.get("verdict", "unknown")] += 1
        for item in obs.get("final_evidence", {}).get("test_quality", []):
            quality["status:" + item.get("status", "unknown")] += 1
            for key in ("candidate_count", "sampled_count", "killed", "survived", "unusable", "not_run", "assertion_killed", "exception_only_killed"):
                quality[key] += item.get(key, 0)
            for subject in item.get("subjects", []):
                c = subject.get("coverage", {})
                if c.get("status") == "observed": coverage.update({"executed": c["executed"], "total": c["total"], "observed_subjects": 1})
        request = a.get("requests")
        if isinstance(request, dict):
            requests.append(request)
            request_errors.update(request.get("errors", {}))
            phases = request.get("phase_metrics", {})
            route_times.append(phases.get("routing", {}).get("wall_seconds")); execution_times.append(phases.get("execution", {}).get("wall_seconds"))
        tool_times.append(obs.get("tool_seconds")); quality_times.append(obs.get("test_quality_seconds"))
        first_writes.append((obs.get("first_write") or {}).get("seconds")); first_tests.append((obs.get("first_verification") or {}).get("seconds")); grade_times.append(row.get("grader_seconds"))
    joint = counts["done_passed"]; false = counts["done_failed"]; correct_incomplete = counts["not_done_passed"]
    n = len(rows) - counts["ungraded_or_ineligible"]
    total = lambda k: sum(r.get(k, 0) for r in requests)
    return {"schema_version": SCHEMA_VERSION, "attempts": len(rows), "eligible": n, "quadrants": dict(counts),
            "artifact_pass_rate": ratio(joint+correct_incomplete, n), "workflow_done_rate": ratio(joint+false,n),
            "joint_success_rate": ratio(joint,n), "incorrect_completion_rate": ratio(false,joint+false),
            "correct_incomplete_rate": ratio(correct_incomplete,n), "outcomes": dict(outcomes), "failures": dict(failures),
            "trace_observed_attempts": trace_count, "model_failure_closeout_events": dict(closeout_events), "model_failure_closeout_tools": dict(closeout_tools),
            "test_conflict_events": dict(conflict_events), "test_conflict_blockers": dict(conflict_blockers), "tool_events": dict(tools), "tool_errors": dict(tool_error),
            "tool_error_rate": ratio(sum(tool_error.values()),sum(tools.values())), "reopened_events": reopened,
            "final_scope_violation_rate": ratio(scope_violations,scope_observed), "scope_rejections": scope_rejections,
            "hallucinated_tools": hallucinated, "loop_flagged_steps": loops, "observed_empty_test_functions": empty_tests,
            "timeout_rate": ratio(outcomes["timeout"],len(rows)), "timeout_last_observed_phase": dict(timeout_stages),
            "request_failure_modes": dict(request_failure_modes), "request_failure_milestones": dict(request_failure_milestones),
            "environment_blocked_rate": ratio(failures["environment_blocked"],len(rows)),
            "script_runtime_verdicts": dict(runtime_verdicts), "final_requirement_statuses": dict(requirements), "final_test_delivery_statuses": dict(final_delivery), "step_rejections": dict(step_reject),
            "gate_statuses": dict(gates), "automatic_gate_statuses": dict(auto), "accepted_steps": ratio(plan_n,plan_d),
            "joint_success_after_rejection": ratio(repaired_tasks,rejected_tasks), "verification_reuse": ratio(reuse_n,reuse_d),
            "historical_last_test_delivery_statuses": dict(delivery), "final_valid_pair_verdicts": dict(pair),
            "external_grader_pair_witnesses": dict(external_pairs),
            "external_grader_mutation_score": ratio(external_mutants["killed"],external_mutants["total"]),
            "current_final_verification": ratio(final_verify["current"],sum(final_verify.values())),
            "pair_applicable_steps": pair_applicable, "pair_final_evidence_rate": ratio(sum(pair.values()),pair_applicable),
            "pair_distinguishes_rate": ratio(pair["distinguishes_change"],sum(pair.values())),
            "pair_distinguishes_among_applicable": ratio(pair["distinguishes_change"],pair_applicable),
            "quality_applicable_steps": quality_applicable,
            "quality_final_evidence_rate": ratio(sum(v for k,v in quality.items() if k.startswith("status:")),quality_applicable),
            "final_valid_mutation_counts": dict(quality), "mutation_score": ratio(quality["killed"],quality["killed"]+quality["survived"]),
            "statement_coverage": {**ratio(coverage["executed"],coverage["total"]), "observed_subjects": coverage["observed_subjects"]},
            "requests": {"observed_attempts": len(requests), "phase_totals": {phase: {key: sum(r.get("phase_metrics", {}).get(phase, {}).get(key, 0) for r in requests) for key in ("started", "ended", "succeeded", "usage_calls", "input_tokens", "output_tokens")} for phase in sorted({p for r in requests for p in r.get("phase_metrics", {})})}, "started": total("started"), "ended": total("ended"), "succeeded": total("succeeded"),
                         "retry_requests": total("retry_requests"), "abandoned_requests": total("abandoned_requests"), "errors": dict(request_errors),
                         "failure_rate": ratio(total("ended")-total("succeeded"),total("ended")),
                         "usage_complete_attempts": sum(r.get("usage_complete") is True for r in requests), "unfinished": sum(len(r.get("in_flight", [])) for r in requests),
                         "latency": distribution(x for r in requests for x in r.get("request_durations_seconds", [])),
                         "first_request_latency": distribution((r.get("first_request_end") or {}).get("elapsed_seconds") for r in requests),
                         "input_tokens_observed": total("input_tokens"), "output_tokens_observed": total("output_tokens"),
                         "usage_observed_requests": total("usage_observed_requests"), "cache_reported_requests": total("cache_reported_requests"),
                         "cache_hit_rate": ratio(total("cache_hit_tokens"),total("cache_hit_tokens")+total("cache_miss_tokens")),
                         "tokens_per_joint_success_observed": (total("input_tokens")+total("output_tokens"))/joint if joint and total("usage_observed_requests") else None},
            "timing": {k: distribution(v) for k,v in (("routing_seconds",route_times),("execution_seconds",execution_times),
                      ("tool_seconds",tool_times),("test_quality_seconds",quality_times),
                      ("ordinary_verification_seconds",[(r.get("agent",{}).get("observations") or {}).get("ordinary_verification_seconds") for r in rows]),
                      ("paired_verification_seconds",[(r.get("agent",{}).get("observations") or {}).get("paired_verification_seconds") for r in rows]),
                      ("model_failure_closeout_seconds",[(r.get("agent",{}).get("observations") or {}).get("model_failure_closeout_seconds") for r in rows]),("first_write_seconds",first_writes),
                      ("first_verification_seconds",first_tests),("grader_seconds",grade_times),
                      ("agent_wall_seconds",[r.get("agent_wall_seconds") for r in rows]))}}
