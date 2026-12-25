"""The whole-system cohort is independent of model behavior and arm order."""
from collections import Counter, defaultdict

from evals.dev_acceptance.overall_cases import local_tasks, real_tasks
from evals.dev_acceptance.overall_dataset import plan, schedule, local_public_files, public_request, calibrate_adapted


def test_overall_cohort_and_stratified_pairs():
    local, real = local_tasks(), real_tasks()
    catalog = plan()
    ids = {c.id for c in local} | {c['id'] for c in real}
    assert len(ids) == catalog['task_count'] == 120
    assert len(local) == 90 and len(real) == 30
    assert catalog['strata'] == {'fix': 31, 'feature': 25, 'test_generation': 39, 'compound': 25}
    assert catalog['repository_strata'] == {'fix': 10, 'feature': 10, 'test_generation': 10}
    assert len(catalog['repositories']) == 7
    assert len(catalog['repeat_sample']) == len(set(catalog['repeat_sample'])) == 30
    slots = schedule(local, real)
    assert slots == schedule(local, real) == catalog['schedule']
    assert len(slots) == len({r['directory'] for r in slots}) == 360
    assert Counter(s['round'] for s in slots) == {1: 240, 2: 60, 3: 60}
    pairs = defaultdict(list)
    for row in slots:
        pairs[row['pair_id']].append(row)
    assert len(pairs) == 180
    assert all(len(group) == 2 and {r['arm'] for r in group} == {'react','full'}
               and len({r['shard'] for r in group}) == 1 for group in pairs.values())
    for round_no, count in ((1,120),(2,30),(3,30)):
        ordered = [r for r in slots if r['round'] == round_no]
        assert len({r['task_id'] for r in ordered}) == count
        assert sum(r['arm'] == 'react' for r in ordered[::2]) == count//2
        assert all(a['pair_id'] == b['pair_id'] for a,b in zip(ordered[::2],ordered[1::2]))


def test_identical_public_input_not_controller_labels(tmp_path):
    for task in local_tasks():
        request = public_request(task, tmp_path, 100)
        assert set(request) == {'goal', 'workspace', 'max_steps_per_flow'}
        assert request['goal'] == task.request()
        files = local_public_files(task)
        assert 'hidden_acceptance.py' not in files
        assert 'tests/test_submission.py' not in files
        if task.domain:
            domain = task.domain
            for private in (domain.hidden, domain.witness, domain.alternate, domain.weak, domain.equivalent):
                assert private not in files.values()
    real = real_tasks()
    assert all(r['qualification']['before']['FAILED'] > 0 and not r['qualification']['reference'].get('FAILED', 0) for r in real)


def test_adapted_compound_grader_rejects_valid_but_weak_test(tmp_path):
    task = next(c for c in local_tasks() if c.id == 'ablation-006')
    result = calibrate_adapted(task, tmp_path/'control')
    assert result['passed']
    assert result['reports']['reference']['passed'] and result['reports']['alternative']['passed']
    assert result['reports']['weak']['reason'] == 'test does not distinguish associated change'
