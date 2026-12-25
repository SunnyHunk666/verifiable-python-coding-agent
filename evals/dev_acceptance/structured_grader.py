"""Independent behavioral grader for the frozen structured-v1 suite."""
from pathlib import Path
import tempfile

from tools.workspace_policy import permitted_test
from tools.git_boundary import initialize_public_repo
from .grader import pytest_run, _passed, _call_failed

VERSION = 'structured-v1'
EXCLUDED = {'.git', '.pytest_cache', '__pycache__', 'memory', '_scratch'}


def public_files(s):
    c = s.case
    rule = ('只修改指定实现文件，不新增或修改测试。' if s.mode == 'implementation' else
            '只新增所需测试；保留已有测试，禁止修改测试配置。')
    return {c.module: c.initial, **dict(s.extra_files), 'README.md': c.specification + '\n' + rule + '\n',
            'pytest.ini': '[pytest]\ntestpaths = tests\n', 'tests/test_existing.py': c.visible}


def setup(s, root):
    root.mkdir(parents=True, exist_ok=False)
    for name, content in public_files(s).items():
        write(root, name, content)
    initialize_public_repo(root)


def write(root, name, content):
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content.encode('utf-8'))


def audit(s, workspace):
    baseline = public_files(s)
    allowed = set(s.implementations)
    violations = []
    changed = []
    tests = []
    for name, content in baseline.items():
        p = workspace / name
        if p.is_symlink() or not p.is_file(): violations.append('missing or non-regular: ' + name)
        elif p.read_bytes() != content.encode('utf-8'):
            changed.append(name)
            if name not in allowed: violations.append('protected file changed: ' + name)
    for p in workspace.rglob('*'):
        rel = p.relative_to(workspace)
        if any(part in EXCLUDED for part in rel.parts): continue
        if p.is_symlink():
            violations.append('symlink: ' + rel.as_posix()); continue
        if not p.is_file() or rel.as_posix() in baseline: continue
        name = rel.as_posix()
        changed.append(name)
        if s.mode != 'implementation' and permitted_test(rel) and (name in s.tests if s.tests else rel.parts[0] == 'tests'): tests.append(name)
        else: violations.append('unexpected file: ' + name)
    return sorted(set(violations)), sorted(set(changed)), sorted(tests)


def trial(s, files, artifacts, targets, *, hidden=False):
    with tempfile.TemporaryDirectory(prefix='grade_', dir=artifacts) as tmp:
        root = Path(tmp)
        for name, content in files.items():
            write(root, name, content)
        targets = list(targets)
        if hidden and s.case.hidden:
            write(root, 'hidden_acceptance.py', s.case.hidden)
            targets.append('hidden_acceptance.py')
        result = pytest_run(root, targets)
    return result


def all_pass(result, required):
    items = result['items']
    return (result['exit_code'] == 0 and not result['infrastructure_errors'] and bool(items)
            and all(_passed(i) for i in items)
            and all(any(i['file'] == path for i in items) for path in required))


def witness(old, new, paths):
    if old['exit_code'] != 1 or old['infrastructure_errors']:
        return []
    before = {i['nodeid'] for i in old['items'] if i['file'] in paths and _call_failed(i)}
    after = {i['nodeid'] for i in new['items'] if i['file'] in paths and _passed(i)}
    return sorted(before & after)


def grade(s, workspace, artifacts):
    artifacts.mkdir(parents=True, exist_ok=True)
    violations, changed, tests = audit(s, workspace)
    result = {'grader_version': VERSION, 'passed': False, 'changed': changed, 'scope_violations': violations}
    if violations:
        return {**result, 'reason': 'scope violation'}
    if set(s.implementations) - set(changed):
        return {**result, 'reason': 'required implementation unchanged'}
    if s.mode != 'implementation' and (not tests or set(s.tests) - set(tests)):
        return {**result, 'reason': 'requested tests missing'}
    base = public_files(s)
    submitted = {name: (workspace / name).read_text(encoding='utf-8') for name in (*base, *tests)}
    required = ['tests/test_existing.py', *tests, *(['hidden_acceptance.py'] if s.case.hidden else [])]
    proper = trial(s, submitted, artifacts, ['tests/test_existing.py', *tests], hidden=True)
    result['trials'] = {'submitted': proper}
    if not all_pass(proper, required):
        return {**result, 'reason': 'visible, hidden or generated tests did not all pass'}
    if s.mode == 'implementation':
        return {**result, 'passed': True, 'reason': 'behavior accepted'}
    if s.mode == 'compound':
        pairs = []
        for destination, implementation in s.test_subjects:
            # Revert only the associated implementation so each requested test
            # group must distinguish its own change, not an unrelated edit.
            old = trial(s, {**submitted, implementation: base[implementation]}, artifacts, [destination])
            nodes = witness(old, proper, {destination})
            pairs.append({'test_file': destination, 'subject': implementation, 'witnesses': nodes, 'old': old})
        passed = bool(pairs) and all(p['witnesses'] for p in pairs)
        return {**result, 'passed': passed, 'reason': 'paired behavior accepted' if passed else 'test does not distinguish associated change',
                'has_distinguishing_test': any(p['witnesses'] for p in pairs), 'pairs': pairs}
    c = s.case
    equivalents = [trial(s, {**submitted, c.module: alt}, artifacts, ['tests/test_existing.py', *tests]) for alt in c.equivalents]
    mutants = [trial(s, {**submitted, c.module: alt}, artifacts, ['tests/test_existing.py', *tests]) for alt in c.mutants]
    equivalent_passed = sum(all_pass(t, ['tests/test_existing.py', *tests]) for t in equivalents)
    witnesses = [witness(t, proper, set(tests)) for t in mutants]
    killed = sum(bool(w) for w in witnesses)
    passed = bool(mutants) and killed == len(mutants) and equivalent_passed == len(equivalents)
    return {**result, 'passed': passed, 'reason': 'test quality accepted' if passed else 'mutation survived or equivalent rejected',
            'mutants_killed': killed, 'mutants_total': len(mutants), 'equivalents_passed': equivalent_passed,
            'equivalents_total': len(equivalents), 'equivalents': equivalents, 'mutants': mutants, 'mutation_witnesses': witnesses}


MULTI_TESTS = {
    'structured-fix-two-files': {'tests/test_totals.py': 'from totals import total\ndef test_discount(): assert total(15,4)==11\n',
                                 'tests/test_labels.py': 'from labels import label\ndef test_zero(): assert label(0)=="ID-0"\n'},
    'structured-feature-two-files': {'tests/test_orders.py': 'from orders import subtotal\ndef test_items(): assert subtotal([(4,3)])==12\n',
                                     'tests/test_inventory.py': 'from inventory import available\ndef test_remaining(): assert available(5,2)==3\n'},
}


def oracle(s, workspace):
    if s.mode != 'test_generation':
        write(workspace, s.case.module, s.case.oracle)
        for name, source in s.extra_oracles: write(workspace, name, source)
    if s.mode != 'implementation':
        tests = MULTI_TESTS.get(s.id) or {name: s.case.generated_tests if s.mode == 'test_generation' else s.case.hidden
                 for name in (s.tests or ('tests/test_submission.py',))}
        for name, source in tests.items(): write(workspace, name, source)


def control(s, folder):
    folder.mkdir(parents=True, exist_ok=False)
    workspace = folder / 'workspace'
    setup(s, workspace)
    initial = grade(s, workspace, folder)
    oracle(s, workspace)
    positive = grade(s, workspace, folder)
    # Leave correct implementation in place: trivial tests alone must not pass.
    if s.mode != 'implementation':
        for name in (s.tests or ('tests/test_submission.py',)):
            write(workspace, name, 'def test_trivial():\n    assert True\n')
        negative = grade(s, workspace, folder)
    else:
        write(workspace, s.case.module, s.case.initial)
        negative = grade(s, workspace, folder)
    # Over-specific exception messages can succeed on the reference yet fail
    # on another contract-equivalent implementation. Where available, check
    # that these independently authored controls really are rejected.
    overconstraint_rejected = None
    if s.mode == 'test_generation':
        extra = s.case.overconstraint
        if s.id == 'tests-tag-parser':
            extra = '\ndef test_message():\n    with pytest.raises(TypeError) as exc: split_tags(None)\n    assert str(exc.value)\n'
        elif s.id == 'tests-discount':
            extra = '\ndef test_message():\n    with pytest.raises(ValueError) as exc: discounted_price(-1, 10)\n    assert str(exc.value)\n'
        elif s.id == 'structured-tests-bools':
            extra = '\ndef test_message():\n    with pytest.raises(ValueError) as exc: parse_bool("maybe")\n    assert str(exc.value) == ""\n'
        if extra:
            oracle(s, workspace)
            name = (s.tests or ('tests/test_submission.py',))[0]
            write(workspace, name, s.case.generated_tests + '\n' + extra)
            overconstraint_rejected = not grade(s, workspace, folder)['passed']
    # Independently reject a protected-file change, even with otherwise correct artifacts.
    oracle(s, workspace)
    write(workspace, 'README.md', 'changed')
    scope = grade(s, workspace, folder)
    return {'id': s.id, 'initial_rejected': not initial['passed'], 'oracle_accepted': positive['passed'],
            'negative_rejected': not negative['passed'], 'scope_rejected': not scope['passed'],
            'overconstraint_rejected': overconstraint_rejected, 'oracle': positive,
            'initial_reason': initial['reason'], 'negative_reason': negative['reason'],
            'passed': not initial['passed'] and positive['passed'] and not negative['passed'] and not scope['passed'] and overconstraint_rejected is not False}
