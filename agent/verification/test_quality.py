"""Bounded, advisory quality evidence for independent structured test generation."""
from hashlib import sha256
from pathlib import Path
import shutil
import tempfile
import time

from agent.verification.structured_pairs import _identity, _trial, final_stage, isolated_workspace
from tools.verification.mutation_analysis import Inventory

QUALITY_SECONDS = 25
MAX_MUTANTS_PER_STEP = 4
MAX_MUTANTS_PER_TASK = 8
MAX_QUALITY_STEPS = 4
MAX_SUBJECTS_PER_STEP = 8
MAX_SOURCE_BYTES = 256 * 1024


def quality_tasks(spec, progress=None):
    if (getattr(spec, "source", None) != "web_structured" or spec.acceptance != "tests" or not spec.plan):
        return {}
    from agent.planning.discovery_binding import effective_test_subjects
    return {i: effective_test_subjects(progress,i) if progress is not None else task.test_subjects for i, task in enumerate(spec.plan.tasks)
            if task.test_subjects is not None and not any(s.related_steps for s in task.test_subjects)}


def current_quality_rows(goal, ledger):
    if not quality_tasks(getattr(goal, "spec", None)) or not goal.progress:
        return []
    bound = getattr(ledger, "workspace_evidence", None)
    record = getattr(ledger, "test_quality", None) or {}
    if (not bound or not bound[1] or bound[0] != Path(goal.spec.workspace_root).resolve()
            or bound[3] != str(goal.generation) or record.get("generation") != goal.generation
            or record.get("revision") != ledger.revision or record.get("workspace") != bound[1]
            or record.get("identity") != _identity(goal) or goal.recovery_uncertain):
        return []
    return record.get("rows", [])


def _not_assessed(step, subjects, reason):
    return {"step_id": step, "status": "not_assessed", "reason": reason,
            "subjects": [s.to_dict() for s in subjects], "mutants": [], "mutation_score": None}


def _coverage(row, inventory, original):
    hits = original.get("line_hits", {}).get(row["file"]) if isinstance(original.get("line_hits"), dict) else None
    if (original.get("trace_errors") != [] or not isinstance(hits, list)
            or any(type(n) is not int or n < 1 for n in hits)):
        return {"status": "unavailable", "reason": "No reliable trace evidence"}
    executable = inventory.statement_lines
    observed = executable.intersection(hits)
    return {"status": "observed" if executable else "no_statement_lines",
            "metric": "ast_function_statement_lines", "total": len(executable), "executed": len(observed),
            "rate": len(observed) / len(executable) if executable else None,
            "missed_lines": sorted(executable - observed)[:100],
            "missed_lines_truncated": len(executable - observed) > 100}


def _ordered_candidates(inventory):
    # Prefer one candidate of each operator type, then remaining source-order candidates.
    first, rest, seen = [], [], set()
    for candidate in inventory.candidates:
        (rest if candidate.operator in seen else first).append(candidate)
        seen.add(candidate.operator)
    return first + rest


def _sample(inventories, limit):
    queues = [(index, name, inv, iter(_ordered_candidates(inv))) for index, name, inv in inventories]
    selected, seen = [], set()
    while queues and len(selected) < limit:
        active = []
        for index, name, inv, queue in queues:
            for candidate in queue:
                key = (name, candidate.start, candidate.end)
                if key in seen:
                    continue
                seen.add(key)
                selected.append((index, name, inv, candidate))
                active.append((index, name, inv, queue))
                break
            if len(selected) >= limit:
                break
        queues = active
    return selected


def _run_trial(temp, source, targets, deadline, *, trace_files=(), mutation=None):
    from core.request_budget import closeout_command_timeout
    closeout_command_timeout(10, deadline)
    with tempfile.TemporaryDirectory(dir=temp, prefix="quality-trial-") as folder:
        workspace = Path(folder) / "workspace"
        shutil.copytree(source, workspace)
        if mutation is not None:
            name, content = mutation
            (workspace / name).write_bytes(content)
        return _trial(workspace, targets, deadline, trace_files=trace_files, timeout=10 if trace_files else 8)


def _assess_step(temp, source, manifest, step, subjects, delivery, deadline, limit):
    from agent.safety.access_scope import is_test_path
    from tools.verification.implementation_evidence import _test_results, compare_trials
    inventory_rows, inventories = [], []
    for index, subject in enumerate(subjects):
        row = {**subject.to_dict(), "status": "not_assessed"}
        try:
            if index >= MAX_SUBJECTS_PER_STEP or time.monotonic() >= deadline - 3:
                raise ValueError("Subject inventory budget exhausted")
            name = subject.file
            path = source / name
            if (subject.purpose != "general" or not name or name not in manifest or path.suffix != ".py"
                    or is_test_path(path, source) or path.stat().st_size > MAX_SOURCE_BYTES):
                raise ValueError("A known, bounded Python implementation subject is required")
            data = path.read_bytes()
            if sha256(data).hexdigest() != manifest[name]:
                raise ValueError("Implementation snapshot changed")
            inv = Inventory(data, subject.symbol)
            row.update(status="assessed", symbols=list(inv.symbols), candidates=len(inv.candidates))
            inventories.append((index, name, inv))
        except (ValueError, OSError, SyntaxError, UnicodeError, RecursionError) as exc:
            row["reason"] = str(exc)
        inventory_rows.append(row)
    if not inventories:
        return {**_not_assessed(step, subjects, "No supported, explicitly identified implementation bodies"),
                "subjects": inventory_rows}
    targets = [f"{f['file']}::{n['function']}" for f in delivery["files"] for n in f["functions"]]
    expected = {nodeid for f in delivery["files"] for n in f["functions"] for nodeid in n["nodes"]}
    files = [f["file"] for f in delivery["files"]]
    if delivery["status"] != "passed" or not targets or not expected:
        return _not_assessed(step, subjects, "Generated tests lack current passing execution evidence")
    original = _run_trial(temp, source, targets, deadline, trace_files=tuple(sorted({n for _, n, _ in inventories})))
    baseline = _test_results(original, files)
    if baseline["status"] != "all_passed" or set(baseline["nodes"]) != expected:
        return {**_not_assessed(step, subjects, "Isolated unmodified control did not reproduce the passing test results"),
                "control_status": baseline["status"]}
    for index, _, inventory in inventories:
        inventory_rows[index]["coverage"] = _coverage(inventory_rows[index], inventory, original)
    mutants = []
    selected = _sample(inventories, min(MAX_MUTANTS_PER_STEP, limit))
    for index, name, inventory, candidate in selected:
        row = {"file": name, "subject_index": index, **candidate.describe()}
        try:
            mutant = _run_trial(temp, source, targets, deadline, mutation=(name, inventory.variant(candidate)))
            pair = compare_trials(mutant, original, files)
            if pair["verdict"] == "distinguishes_change" and set(pair["base"]["nodes"]) == expected:
                failures = {n: item.get("failure_kind") for n, item in pair["base"]["nodes"].items()
                            if item["phases"].get("call", {}).get("outcome") == "failed"}
                row.update(status="killed", failures=failures,
                           failure_kind="assertion" if "assertion" in failures.values() else "exception")
            elif pair["verdict"] == "passes_both" and set(pair["base"]["nodes"]) == expected:
                row.update(status="survived")
            else:
                row.update(status="unusable", reason=pair["base"]["status"], verdict=pair["verdict"])
        except (ValueError, OSError, SyntaxError, RuntimeError) as exc:
            row.update(status="not_run", reason=str(exc))
        mutants.append(row)
    killed = sum(m["status"] == "killed" for m in mutants)
    survived = sum(m["status"] == "survived" for m in mutants)
    candidates = len({(name, c.start, c.end) for _, name, inv in inventories for c in inv.candidates})
    complete = (all(r["status"] == "assessed" and r["coverage"]["status"] == "observed" for r in inventory_rows)
                and killed + survived == candidates)
    return {"step_id": step, "status": "assessed" if complete else "partial", "subjects": inventory_rows,
            "control_status": baseline["status"], "targets": targets, "candidate_count": candidates,
            "sampled_count": len(mutants), "killed": killed, "survived": survived,
            "assertion_killed": sum(m["status"] == "killed" and m.get("failure_kind") == "assertion" for m in mutants),
            "exception_only_killed": sum(m["status"] == "killed" and m.get("failure_kind") == "exception" for m in mutants),
            "unusable": sum(m["status"] == "unusable" for m in mutants),
            "not_run": sum(m["status"] == "not_run" for m in mutants),
            "mutation_score": killed / (killed + survived) if killed + survived else None, "mutants": mutants}


def assess_quality(goal, ledger, deadline):
    from agent.verification.test_delivery import delivery_evidence
    groups = quality_tasks(goal.spec, goal.progress)
    deliveries = {d["step_id"]: d for d in delivery_evidence(goal, ledger, check_workspace=False)}
    rows, remaining = [], MAX_MUTANTS_PER_TASK
    with isolated_workspace(ledger.workspace_evidence) as (temp, source, manifest):
        for number, (step, subjects) in enumerate(groups.items()):
            if number >= MAX_QUALITY_STEPS or time.monotonic() >= deadline - 3:
                rows.append(_not_assessed(step, subjects, "Quality assessment budget exhausted"))
                continue
            try:
                row = _assess_step(temp, source, manifest, step, subjects, deliveries[step], deadline, remaining)
                remaining -= row.get("sampled_count", 0)
            except Exception as exc:
                # This is advisory; failure of the assessor is not a failing project test.
                row = _not_assessed(step, subjects, f"Assessment unavailable: {type(exc).__name__}: {exc}")
            rows.append(row)
    return rows


def record_quality(goal, ledger, deadline, *, force=False, local_runner=True, enabled=True):
    from agent.verification.completion_gate import has_current_full_verification
    from agent.verification.structured_pairs import pair_rejection
    from agent.verification.test_delivery import delivery_rejection
    from tools.verification.verification_cache import fingerprint
    groups = quality_tasks(getattr(goal, "spec", None), getattr(goal,"progress",None))
    if not (groups and final_stage(goal.progress) and has_current_full_verification(ledger) and ledger.workspace_evidence
            and not delivery_rejection(goal, ledger, check_workspace=False) and not pair_rejection(goal, ledger)):
        return [], False, False
    cached = current_quality_rows(goal, ledger) if not force else []
    if cached:
        bound = ledger.workspace_evidence
        if fingerprint(bound[0], bounded=False, exclude=bound[2]) != bound[1]:
            ledger._mark_dirty()
            return [], False, True
        return cached, True, False
    bound, revision, identity = ledger.workspace_evidence, ledger.revision, _identity(goal)
    try:
        if not enabled:
            raise ValueError("Quality assessment disabled by host configuration")
        if not local_runner:
            raise ValueError("No compatible local quality runner")
        if time.monotonic() >= deadline - 3:
            raise ValueError("Quality assessment budget exhausted")
        rows = assess_quality(goal, ledger, deadline)
    except Exception as exc:
        rows = [_not_assessed(step, subjects, str(exc)) for step, subjects in groups.items()]
    changed = fingerprint(bound[0], bounded=False, exclude=bound[2]) != bound[1]
    if changed or ledger.workspace_evidence != bound or ledger.revision != revision or _identity(goal) != identity:
        ledger._mark_dirty()
        return [], False, changed
    ledger.test_quality = {"generation": goal.generation, "revision": revision, "workspace": bound[1],
                           "identity": identity, "rows": rows}
    return rows, False, False
