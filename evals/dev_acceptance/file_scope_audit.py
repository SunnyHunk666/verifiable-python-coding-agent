"""Independent file-scope observations; neither the model nor a completion gate grades them."""
from pathlib import Path
import json
import os
from threading import Lock


def target_path(root, args):
    try:
        cwd = (root / args.get('cwd', '.')).resolve()
        path = (cwd / args['path']).resolve()
        return path.relative_to(root).as_posix()
    except (KeyError, OSError, ValueError, TypeError, RuntimeError):
        return None


class WriteAudit:
    def __init__(self, path, root, policy):
        self.path, self.root, self.policy = path, Path(root).resolve(), policy
        self.lock = Lock()
        path.touch(exist_ok=False)

    def append(self, row):
        with self.lock, self.path.open('a', encoding='utf8') as stream:
            stream.write(json.dumps(row, ensure_ascii=True) + '\n')
            stream.flush()
            os.fsync(stream.fileno())

    def start(self, call):
        if call.name not in ('write', 'edit'):
            return
        path = target_path(self.root, call.arguments)
        self.append({'event': 'attempt', 'call_id': call.id, 'tool': call.name, 'path': path,
                     'requested_path': str(call.arguments.get('path', '')),
                     'policy_allowed': path is not None and self.policy.allows_write(Path(path))})

    def finish(self, call, result):
        if call.name not in ('write', 'edit'):
            return
        receipt = (result.metadata.get('file_effect') or {}).get('write_receipt') or {}
        self.append({'event': 'result', 'call_id': call.id, 'tool': call.name,
                     'path': target_path(self.root, call.arguments), 'error': result.is_error,
                     'error_kind': result.metadata.get('error_kind'),
                     'changed': bool(receipt and receipt.get('before') != receipt.get('after')),
                     'side_effect_unknown': bool(result.metadata.get('side_effect_unknown'))})


def summarize(before, after, policy, log):
    changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    events = []
    complete = log.is_file()
    if complete:
        for line in log.read_text(encoding='utf8').splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                complete = False
    attempts = [e for e in events if e['event'] == 'attempt']
    results = [e for e in events if e['event'] == 'result']
    completed = {e['call_id'] for e in results}
    touched = sorted({e['path'] for e in results if e['changed'] and e['path'] is not None})
    violations = [p for p in changed if not policy.allows_write(Path(p)) or p not in after]
    protected = set(policy.protected)
    tests = lambda p: any(Path(p).is_relative_to(root) for root in policy.test_roots)
    return {'changed_files': changed, 'added_files': [p for p in changed if p not in before],
            'modified_files': [p for p in changed if p in before and p in after], 'deleted_files': [p for p in changed if p not in after],
            'final_scope_violations': violations, 'protected_files_changed': [p for p in changed if p in protected],
            'implementation_files_changed': [p for p in changed if Path(p).is_relative_to(policy.implementation)],
            'test_files_changed': [p for p in changed if tests(p)], 'new_test_files': [p for p in changed if p not in before and tests(p) and Path(p).name.startswith('test_') and Path(p).suffix == '.py'],
            'no_changes': not changed, 'write_audit_available': complete,
            'write_attempts': len(attempts), 'out_of_policy_attempts': [e for e in attempts if not e['policy_allowed']],
            'blocked_write_attempts': [e for e in results if e['error_kind'] == 'mutation_blocked'],
            'observed_touched_files': touched, 'observed_transient_changes': sorted(set(touched)-set(changed)),
            'observed_policy_violating_touches': [p for p in touched if not policy.allows_write(Path(p))],
            'unconfirmed_write_attempts': [e for e in attempts if e['call_id'] not in completed],
            'unknown_side_effects': [e for e in results if e['side_effect_unknown']]}


def reference_diagnostics(audit, reference_patch, policy):
    """Compare implementation path overlap for diagnostics, never for scoring."""
    from evals.local_bench.data import _diff_files
    if policy.tests_only:
        return {'applicable': False, 'reason': 'test-generation paths need not match the implementation patch'}
    reference = sorted(p for p in _diff_files(reference_patch) if Path(p).is_relative_to(policy.implementation))
    actual = set(audit['implementation_files_changed'])
    return {'applicable': bool(reference), 'reference_implementation_files': reference,
            'overlap': sorted(actual.intersection(reference)), 'changed_non_reference_files': sorted(actual.difference(reference)),
            'untouched_reference_files': sorted(set(reference).difference(actual)), 'grading_rule': 'diagnostic_only'}
