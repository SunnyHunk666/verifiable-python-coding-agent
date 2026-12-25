"""Bounded closeout for an unresolved red test-only task.

This is a liveness guard, NOT a semantic oracle or a passing gate. A failed
new test may be wrong, or the read-only implementation/specification may be
inconsistent. Preserve the failure, offer review, then block unchanged work.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
from pathlib import Path

from agent.verification.completion_gate import has_current_full_verification
from agent.safety.access_scope import is_test_path
from agent.safety.task_scope import scope_for
from agent.planning.discovery_binding import effective_test_subjects, subject_binding_rejection
from agent.verification.requirement_evidence import _node_status
from agent.verification.test_delivery import submitted_nodes
from tools.verification.verification_cache import fingerprint

REVIEW_ROUNDS = 2
MAX_REPORTED_NODES = 64
TEST_ONLY_GUIDANCE = (
    "For done, the full test suite must pass at the current revision. "
    "This is a test-only task: do not modify the implementation, existing protected tests, "
    "or configuration. A failed generated test may be a test defect or expose a mismatch "
    "with the requested behavior. Review the assertion and actual result; correct genuine "
    "test defects, but do not remove or weaken a justified assertion merely to get green. "
    "If the failure cannot be resolved within the authorized scope, call "
    "goal_complete(status='blocked', reason='what fails and what needs clarification'). "
    "A failure is not a passing acceptance result."
)


def is_test_only_plan(spec) -> bool:
    plan = getattr(spec, 'plan', None)
    if getattr(spec, 'source', None) != 'web_structured' or getattr(spec, 'acceptance', None) != 'tests' or not plan:
        return False
    writes = [task for task in plan.tasks if task.mutating]
    return bool(writes) and all(task.workflow == 'test_generation' and task.test_subjects is not None for task in writes)


def _test_step(goal):
    if not goal.active or goal.recovery_uncertain or not is_test_only_plan(goal.spec) or goal.progress is None:
        return None
    progress = goal.progress
    writes = [i for i, task in enumerate(progress.plan.tasks) if task.mutating]
    # Only a single final test-delivery stage; never skip unfinished distinct
    # deliveries or an implementation/paired validation stage.
    if len(writes) != 1:
        return None
    step = writes[0]
    if step != len(progress.plan.tasks) - 2 or progress.plan.tasks[-1].workflow != 'verification':
        return None
    if progress.index == step:
        return step, progress
    if progress.index == step + 1:
        # A receipt may have advanced to verification after a red test run.
        # Inspect the test stage as it was scoped, without altering live progress.
        shadow = deepcopy(progress)
        if shadow.reopen_from(step) != step:
            return None
        return step, shadow
    return None


def _current_artifacts(goal, progress, step, root):
    if goal.file_changes_partial or not goal.changed_files:
        return None
    scope = scope_for(goal.spec, progress.current, progress)
    digests = {}
    try:
        for name in goal.changed_files:
            path = root / name
            if (path.resolve() != path or not path.is_file() or not scope.permits(path, write=True)
                    or not is_test_path(path, root) or Path(name).parts[:1] == ('_scratch',)):
                return None
            native = str(path.relative_to(root))
            before, after = goal.file_changes[name]
            if native not in progress.artifact_baselines or progress.artifact_baselines[native] != before:
                return None
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual != after:
                return None
            digests[native] = actual
        changed = progress.changed_artifacts(digests)
        if set(changed) != set(digests):
            return None
        nodes, issue = submitted_nodes(progress, root, changed)
        if issue or not nodes:
            return None
        subjects = effective_test_subjects(progress, step)
        if (not subjects or any(not s.file or s.related_steps for s in subjects)
                or subject_binding_rejection(progress, step, root)):
            return None
        subject_digests = {}
        for subject in subjects:
            path = root / subject.file
            if (path.resolve() != path or not path.is_file() or scope.permits(path, write=True)
                    or not path.is_relative_to(root) or is_test_path(path, root)):
                return None
            subject_digests[subject.file] = hashlib.sha256(path.read_bytes()).hexdigest()
        return ({Path(n).as_posix(): d for n, d in digests.items()}, nodes, subjects, subject_digests)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return None


def _failed_nodes(last, new_nodes):
    """Require real collected call-phase failures, not infrastructure/setup red."""
    commands = last.get('verification', {}).get('commands', [])
    failed = [c for c in commands if c.get('status') == 'failed']
    if len(failed) != 1 or any(c.get('status') not in ('passed', 'failed') for c in commands):
        return None
    command = failed[0]
    if command.get('command') != 'python -m pytest -q' or command.get('exit_code') != 1:
        return None
    observation = command.get('pytest') or {}
    if observation.get('collection_errors') or observation.get('infrastructure_errors') or not observation.get('items'):
        return None
    prefixes = {f'{name}::{function}' for name, functions in new_nodes.items() for function in functions}
    seen = set();covered = set();failures = [];passed = 0
    for item in observation['items']:
        node = item.get('nodeid', '')
        if not node or node in seen or item.get('file') != node.split('::', 1)[0]:
            return None
        seen.add(node)
        matches = {prefix for prefix in prefixes if node == prefix or node.startswith(prefix + '[')}
        phases = item.get('phases', {})
        if item.get('strict_xpass'):
            return None  # A strict XPASS is not a failing behavior assertion.
        status = _node_status(item)
        if status == 'failed':
            if not matches:
                return None  # Existing tests failing is a different diagnosis.
            failures.append(node)
        elif any(p.get('outcome') == 'failed' for p in phases.values()):
            return None  # setup/teardown/strict xpass or inconsistent observation.
        elif status == 'passed' and matches:
            passed += 1
        if matches:
            if status not in ('passed', 'failed'):
                return None  # Do not mistake skipped/xfail generated tests for delivery.
            covered.update(matches)
    if not failures or covered != prefixes:
        return None
    return sorted(failures), passed


def current_test_conflict(goal, ledger):
    """Return observed failure evidence for the live workspace, or abstain.

    No check claims the failing assertion is semantically correct. Fingerprint
    and per-artifact/subject digests bind evidence to current generation and
    actual content; a red verification increments revision even without edits.
    """
    active = _test_step(goal)
    if active is None or ledger is None:
        return None
    step, progress = active
    last = ledger.last_verification or {}
    bound = ledger.observed_workspace
    root = Path(goal.spec.workspace_root).resolve()
    if (not bound or bound[0] != root or bound[3] != str(goal.generation)
            or not bound[1] or last.get('revision') != ledger.revision
            or last.get('test_ok') is not False or last.get('verify_scope') != 'full'
            or last.get('inputs_stable') is not True or last.get('tests_ran') is not True
            or last.get('tested_nothing') or last.get('verification_reused')
            or last.get('side_effect_unknown') or last.get('workspace_scope_violations')):
        return None
    if fingerprint(root, bounded=False, exclude=bound[2]) != bound[1]:
        return None
    artifacts = _current_artifacts(goal, progress, step, root)
    if artifacts is None:
        return None
    digests, nodes, subjects, subject_digests = artifacts
    result = _failed_nodes(last, nodes)
    if result is None:
        return None
    failed, passed = result
    return {'kind': 'unresolved_test_failure', 'step_id': step, 'generation': goal.generation,
            'revision': ledger.revision, 'workspace_sha256': bound[1], 'artifacts': digests,
            'subjects': [s.to_dict() for s in subjects], 'subject_sha256': subject_digests,
            'failed_nodes': failed[:MAX_REPORTED_NODES], 'failed_count': len(failed),
            'failed_nodes_sha256': hashlib.sha256('\n'.join(failed).encode()).hexdigest(),
            'passed_generated_count': passed, 'semantic_verdict': 'undetermined'}


def conflict_reason(evidence):
    shown = ', '.join(evidence['failed_nodes'][:5])
    return (f"Generated tests still fail on the read-only implementation ({evidence['failed_count']} call-phase failures: {shown}). "
            "The current tests and implementation disagree; the runtime cannot decide whether the assertions, "
            "specification, or implementation are wrong. Preserve the files and review the expected behavior "
            "or authorize a separate implementation repair. No passing acceptance was recorded.")


def conflict_key(evidence):
    return (evidence['generation'], evidence['step_id'], evidence['workspace_sha256'], evidence['failed_nodes_sha256'])


@dataclass
class TestConflictGuard:
    """Live-only no-progress allowance; never restore an old red receipt as current."""
    key: tuple | None = None
    review_rounds: int = 0

    def observe(self, goal, ledger):
        evidence = current_test_conflict(goal, ledger)
        if evidence is None:
            # A no-op write can still invalidate the ledger revision. It
            # cannot authorize a block, but it also must not buy infinite
            # review rounds if a fresh red run has identical bytes and nodes.
            # A genuinely new red fingerprint starts a fresh review; green
            # evidence ends the red episode.
            if has_current_full_verification(ledger):
                self.key = None
                self.review_rounds = 0
            return None, None
        key = conflict_key(evidence)
        if key != self.key:
            self.key = key
            self.review_rounds = 0
            return 'review', evidence
        self.review_rounds += 1
        evidence['review_rounds'] = self.review_rounds
        return ('block' if self.review_rounds >= REVIEW_ROUNDS else 'review'), evidence
