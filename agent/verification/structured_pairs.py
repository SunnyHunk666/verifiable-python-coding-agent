"""Step-bound, isolated paired verification for structured Web test delivery.

Only trusted local workspaces are supported: temporary copies are not an OS
sandbox. The legacy repository/Docker paired runner is deliberately unchanged.
"""
from base64 import b64decode, b64encode
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time

MAX_FILE = 1024 * 1024
MAX_BASELINES = 4 * MAX_FILE
MAX_GROUPS = 8
MAX_WORKSPACE = 64 * 1024 * 1024


def pair_tasks(plan):
    return {i: tuple(sorted({dep for s in t.test_subjects or () for dep in s.related_steps}))
            for i, t in enumerate(plan.tasks) if any(s.related_steps for s in t.test_subjects or ())}


def requires_structured_pairs(spec):
    return bool(getattr(spec, "source", None) == "web_structured" and spec.acceptance == "tests"
                and spec.plan and pair_tasks(spec.plan))


def final_stage(progress):
    return progress.current is None or (progress.index == len(progress.plan.tasks) - 1
                                       and progress.current.workflow == "verification")


def snapshot_bytes(entry):
    if entry is None:
        return None
    if (not isinstance(entry, dict) or set(entry) != {"sha256", "content"}
            or not isinstance(entry["content"], str) or len(entry["content"]) > 4 * ((MAX_FILE + 2) // 3)):
        raise ValueError("invalid implementation snapshot")
    data = b64decode(entry["content"], validate=True)
    if len(data) > MAX_FILE or sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError("implementation snapshot digest mismatch")
    return data


def validate_baselines(plan, baselines, receipts=None, artifact_baselines=None):
    from agent.planning.discovery_binding import planned_implementation_paths, relative_name, implementation_name
    if not isinstance(baselines, dict):
        raise ValueError("invalid implementation baselines")
    related = {str(i) for steps in pair_tasks(plan).values() for i in steps}
    total = 0
    for step, files in baselines.items():
        if step not in related or not isinstance(files, dict) or not files:
            raise ValueError("implementation snapshot is not bound to a planned step/file")
        task = plan.tasks[int(step)]
        allowed = set(planned_implementation_paths(plan, receipts or {}, int(step)))
        if not task.target_file and not allowed:
            # A rewind can remove a registration. Retain captured paths only
            # if they are still backed by the durable artifact baseline;
            # new discovery must retain these paths before another edit.
            allowed = {relative_name(n) for n in (artifact_baselines or {}) if implementation_name(n)}
        if (task.target_file and set(files) != {task.target_file}) or (not task.target_file and not set(files) <= allowed):
            raise ValueError("implementation snapshot is not bound to a planned step/file")
        for entry in files.values():
            total += len(snapshot_bytes(entry) or b"")
    if total > MAX_BASELINES:
        raise ValueError("implementation snapshots exceed budget")


def remember_implementation(progress, root, path):
    from agent.planning.discovery_binding import planned_implementation_paths
    step = progress.index
    if not any(step in steps for steps in pair_tasks(progress.plan).values()):
        return
    name = path.relative_to(root).as_posix()
    if name in progress.implementation_baselines.get(str(step), {}):
        return
    if name not in planned_implementation_paths(progress.plan, progress.receipts, step):
        raise ValueError("implementation snapshot target does not match the plan")
    entry = None
    if path.exists():
        with path.open("rb") as source:
            data = source.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            raise ValueError("implementation file exceeds paired snapshot budget")
        entry = {"sha256": sha256(data).hexdigest(), "content": b64encode(data).decode("ascii")}
    # An older checkpoint may have tracked a write without storing its bytes.
    # Do not silently label the already-edited implementation as the old one.
    raw = str(path.relative_to(root))
    if raw in progress.artifact_baselines:
        expected = progress.artifact_baselines[raw]
        for receipt in progress.receipts.values():
            if raw in receipt.get("artifacts", {}):
                expected = receipt["artifacts"][raw]
        if (entry["sha256"] if entry else None) != expected:
            raise ValueError("pre-edit implementation snapshot unavailable; cannot capture after edits")
    proposed = {**progress.implementation_baselines, str(step): {**progress.implementation_baselines.get(str(step), {}), name: entry}}
    validate_baselines(progress.plan, proposed, progress.receipts, progress.artifact_baselines)
    progress.implementation_baselines = proposed


def _identity(goal):
    progress = goal.progress
    # Include receipts as well as baseline digests. Reopening a step or
    # registering additional nodes cannot silently reuse an older comparison.
    payload = [progress.plan.to_dict(), {key: receipt for key, receipt in progress.receipts.items()
                                        if progress.plan.tasks[int(key)].workflow != "verification"},
               {step: {name: entry["sha256"] if entry else None for name, entry in files.items()}
                for step, files in progress.implementation_baselines.items()}]
    return sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def current_pair_rows(goal, ledger):
    if not requires_structured_pairs(getattr(goal, "spec", None)):
        return []
    record = getattr(ledger, "structured_pairs", None) or {}
    bound = getattr(ledger, "workspace_evidence", None)
    if (not bound or not bound[1] or bound[0] != Path(goal.spec.workspace_root).resolve()
            or bound[3] != str(goal.generation) or record.get("generation") != goal.generation
            or record.get("revision") != ledger.revision or record.get("workspace") != bound[1]
            or record.get("identity") != _identity(goal) or goal.recovery_uncertain):
        return []
    return record.get("rows", [])


def pair_rejection(goal, ledger):
    if not requires_structured_pairs(getattr(goal, "spec", None)):
        return None
    rows = {r["step_id"]: r for r in current_pair_rows(goal, ledger)}
    for step in pair_tasks(goal.progress.plan):
        row = rows.get(step)
        if not row:
            return f"Run run_tests({{}}) after registering all test steps to obtain paired evidence for step {step}."
        if row["verdict"] != "distinguishes_change":
            status = row.get("base", {}).get("status")
            advice = ("The old version failed before executing the test body. Inspect collection/setup and use a "
                      "behavior assertion or API call in the test body; do not deliberately fail unrelated tests."
                      if status in ("collection_error", "fixture_error") else
                      "Generated tests must distinguish the related original and submitted implementation.")
            return (f"Paired verification at step {step}: {row['verdict']}. "
                    + row.get("reason", advice))
    return None


def reopen_pair_step(goal, ledger):
    """Only reopen for actionable test problems; infrastructure errors need retry."""
    for row in current_pair_rows(goal, ledger):
        if (row["verdict"] in ("passes_both", "different_tests")
                or row["verdict"] == "unusable_execution" and row.get("base", {}).get("status") in
                ("collection_error", "fixture_error", "incomplete_test_body", "missing_test_body")):
            return goal.progress.reopen_from(row["step_id"])
        if row["verdict"] != "distinguishes_change":
            break
    return None


def _prepare_group(goal, step, related, files, delivery):
    from agent.planning.discovery_binding import changed_implementation_paths, relative_name, effective_test_subjects
    progress = goal.progress
    overlays = {}
    changed = {j: changed_implementation_paths(progress.plan, progress.receipts, j)
               for j, t in enumerate(progress.plan.tasks) if t.workflow in ('bugfix', 'feature')}
    for subject in effective_test_subjects(progress, step) or ():
        if subject.related_steps and (not subject.file or not any(subject.file in changed.get(j, ()) for j in subject.related_steps)):
            raise ValueError("Missing concrete subject binding to the associated implementation")
    for index in related:
        baseline = progress.implementation_baselines.get(str(index), {})
        names = changed.get(index, ())
        if not names or not set(names) <= set(baseline):
            raise ValueError(f"Missing pre-edit snapshot or implementation receipt for step {index}")
        for name in names:
            preceding = [digest for j in range(index) for raw, digest in
                         progress.receipts.get(str(j), {}).get("artifacts", {}).items() if relative_name(raw) == name]
            snapshot_digest = baseline[name]["sha256"] if baseline[name] else None
            if preceding and snapshot_digest != preceding[-1]:
                raise ValueError(f"Pre-edit snapshot for step {index} no longer matches the preceding step on {name}")
            if name not in overlays:
                overlays[name] = snapshot_bytes(baseline[name])
            # Include dynamic paths in overlap detection as well as static tasks.
            if any(j not in related and name in paths for j, paths in changed.items() if j > index):
                raise ValueError(f"Overlapping, unrelated edits to {name}; cannot isolate the associated steps")
            last = max(j for j in related if name in changed.get(j, ()))
            submitted = {relative_name(p): d for p, d in progress.receipts[str(last)].get("artifacts", {}).items()}
            if files.get(name) != submitted.get(name) or files.get(name) is None:
                raise ValueError(f"Submitted implementation {name} no longer matches its receipt")
    row = delivery[step]
    if row["status"] != "passed":
        raise ValueError("Generated tests lack current passing execution evidence")
    targets = [f"{f['file']}::{n['function']}" for f in row["files"] for n in f["functions"]]
    expected = {nodeid for f in row["files"] for n in f["functions"] for nodeid in n["nodes"]}
    if not targets or not expected or set(overlays) & {f["file"] for f in row["files"]}:
        raise ValueError("Missing or conflicting test artifacts")
    if all(data is not None and sha256(data).hexdigest() == files.get(name) for name, data in overlays.items()):
        raise ValueError("Associated implementation has no net difference from its pre-edit snapshot")
    return overlays, targets, expected, [f["file"] for f in row["files"]]


def _trial(workspace, targets, deadline, *, trace_files=(), timeout=45):
    from core.request_budget import closeout_command_timeout
    from tools.verification.verify import _subprocess_runner
    from tools.verification.verification_cache import fingerprint
    before = fingerprint(workspace)
    if before is None:
        raise ValueError("Cannot fingerprint isolated test inputs")
    try:
        result = _subprocess_runner(shlex.join(["python", "-m", "pytest", "-q", *targets]),
                                    str(workspace), closeout_command_timeout(timeout, deadline), observe_pytest=True,
                                    trace_files=trace_files)
    except subprocess.TimeoutExpired:
        return {"timed_out": True, "exit_code": None, "items": []}
    code, output = result
    observation = getattr(result, "observation", None) or {}
    return {**observation, "exit_code": code, "output": output,
            "infrastructure_errors": bool(not observation or before != fingerprint(workspace)
                                          or observation.get("infrastructure_errors"))}


def _compare_group(source, temp, step, overlays, targets, expected, files, deadline):
    from tools.verification.implementation_evidence import compare_trials
    trials = []
    with tempfile.TemporaryDirectory(dir=temp, prefix=f"step-{step}-") as folder:
        for side in ("base", "submitted"):
            workspace = Path(folder) / side
            shutil.copytree(source, workspace)
            if side == "base":
                for name, data in overlays.items():
                    path = workspace / name
                    if data is None:
                        path.unlink()
                    else:
                        path.write_bytes(data)
            trials.append(_trial(workspace, targets, deadline))
    pair = compare_trials(*trials, files)
    # Existing unrelated tests in these files cannot make the pair succeed.
    if pair["verdict"] in ("distinguishes_change", "passes_both") and (
            set(pair["base"]["nodes"]) != expected or set(pair["submitted"]["nodes"]) != expected):
        pair["verdict"] = "different_tests"
    return pair


@contextmanager
def isolated_workspace(bound):
    """Freeze the currently verified workspace; never edit the live project."""
    from tools.verification.verification_cache import fingerprint
    root, expected_workspace, exclude, _ = bound
    files = {}
    if fingerprint(root, bounded=True, exclude=exclude, file_digests=files) != expected_workspace:
        raise ValueError("Workspace changed or exceeds isolated copy budget (64 MiB / 5000 files)")
    with tempfile.TemporaryDirectory(prefix="openclaw-pairs-") as directory:
        temp = Path(directory).resolve()
        if temp.is_relative_to(root):
            raise ValueError("Paired scratch directory must be outside the live workspace")
        source = temp / "current"
        source.mkdir()
        total = 0
        for name, digest in files.items():
            path = root / name
            if path.resolve() != path or not path.is_file():
                raise ValueError("Workspace file changed while copying")
            with path.open("rb") as stream:
                data = stream.read(MAX_WORKSPACE - total + 1)
            total += len(data)
            if total > MAX_WORKSPACE:
                raise ValueError("Workspace grew beyond isolated copy budget")
            if sha256(data).hexdigest() != digest:
                raise ValueError("Workspace file changed while copying")
            dest = source / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        if fingerprint(root, bounded=False, exclude=exclude) != expected_workspace:
            raise ValueError("Workspace changed while copying")
        yield temp, source, files


def run_pairs(goal, ledger, deadline, *, completed=None):
    from agent.verification.test_delivery import delivery_evidence
    from core.request_budget import closeout_command_timeout
    groups = pair_tasks(goal.progress.plan)
    completed = completed or {}
    if len(groups) > MAX_GROUPS:
        raise ValueError("Too many paired test groups for one task")
    delivery = {r["step_id"]: r for r in delivery_evidence(goal, ledger, check_workspace=False)}
    rows = []
    with isolated_workspace(ledger.workspace_evidence) as (temp, source, files):
        for step, related in groups.items():
            if step in completed:
                rows.append(completed[step])
                continue
            row = {"step_id": step, "related_steps": list(related)}
            try:
                closeout_command_timeout(45, deadline)
                overlays, targets, nodes, test_files = _prepare_group(goal, step, related, files, delivery)
                row.update(_compare_group(source, temp, step, overlays, targets, nodes, test_files, deadline),
                           reverted_files=list(overlays), targets=targets)
            except (ValueError, OSError, RuntimeError) as exc:
                row.update(verdict="unusable_execution", reason=str(exc))
            rows.append(row)
    return rows


def record_structured_pairs(result, goal, ledger, deadline, force=False, *, local_runner=True):
    from tools.builtins.tool_def import ToolOutput
    from agent.verification.test_delivery import delivery_rejection
    from tools.verification.verification_cache import fingerprint
    if not (requires_structured_pairs(goal.spec) and final_stage(goal.progress)
            and result.metadata.get("test_ok") and ledger.workspace_evidence):
        return result
    if delivery_rejection(goal, ledger, check_workspace=False):
        return result
    bound, revision, identity = ledger.workspace_evidence, ledger.revision, _identity(goal)
    rows = current_pair_rows(goal, ledger) if not force else []
    completed = {row["step_id"]: row for row in rows if row["verdict"] == "distinguishes_change"}
    groups = pair_tasks(goal.progress.plan)
    reused = set(completed) == set(groups)
    if not reused:
        try:
            if not local_runner:
                raise ValueError("Structured pairs need a compatible isolated local runner; repository runner not substituted")
            rows = run_pairs(goal, ledger, deadline, completed=completed)
        except (ValueError, OSError, RuntimeError) as exc:
            rows = [completed.get(step) or {"step_id": step, "related_steps": list(related),
                                            "verdict": "unusable_execution", "reason": str(exc)}
                    for step, related in groups.items()]
        workspace_changed = fingerprint(bound[0], bounded=False, exclude=bound[2]) != bound[1]
        if (ledger.workspace_evidence != bound or ledger.revision != revision or _identity(goal) != identity or workspace_changed):
            ledger._mark_dirty()
            return ToolOutput(str(result) + "\nWorkspace changed during paired verification. Reconcile the workspace before retrying.",
                              {**result.metadata, "test_ok": False, "side_effect_unknown": workspace_changed})
        ledger.structured_pairs = {"generation": goal.generation, "revision": revision, "workspace": bound[1],
                                   "identity": identity, "rows": rows}
    lines = []
    for row in rows:
        lines.append(f"step {row['step_id']} vs implementation steps {row['related_steps']}: {row['verdict']}"
                     + (f" ({row['reason']})" if row.get("reason") else ""))
        for side in ("base", "submitted"):
            if side in row:
                trial = row[side]
                lines.append(f"  {side}: {trial['status']}")
                if row["verdict"] != "distinguishes_change" and trial.get("failure_output"):
                    lines.append(trial["failure_output"][-800:])
    brief = "\n".join(lines)
    return ToolOutput(str(result) + "\nStructured paired verification:\n" + brief,
                      {**result.metadata, "structured_pairs": rows, "structured_pairs_reused": reused,
                       "structured_pair_reused_steps": sorted(completed)})
