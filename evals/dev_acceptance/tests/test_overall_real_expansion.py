"""Check repository-first selection and preregistered scheduling, no API."""
from collections import Counter, defaultdict

from evals.dev_acceptance.overall_cases import REAL_IDS
from evals.dev_acceptance.overall_real_expansion import expanded_repository_tasks, plan, schedule, EXCLUDED


def test_repository_first_freezes_ninety_distinct_historical_instances():
    rows = expanded_repository_tasks()
    ids = {r['id'] for r in rows}
    assert len(rows) == len(ids) == 90
    assert not ids.intersection(EXCLUDED) and set(REAL_IDS) <= ids
    assert Counter(r['kind'] for r in rows) == {'fix':45, 'feature':14, 'test_generation':31}
    assert len({r['repository'] for r in rows}) == 7
    assert all(r['qualification']['before']['FAILED'] >= 1 and r['qualification']['reference']['PASSED'] >= 1
               and not r['qualification']['reference'].get('FAILED', 0) for r in rows)


def test_repository_repeats_are_preregistered_pairs_not_extra_tasks():
    rows = expanded_repository_tasks()
    manifest = plan()
    slots = schedule(rows)
    assert slots == schedule(rows) == manifest['schedule']
    assert manifest['repository_primary_tasks'] == 90 and manifest['local_supplement_tasks'] == 90
    assert manifest['primary_attempts'] == 180 and len(slots) == 300
    assert len(manifest['repeat_sample']) == 30
    assert Counter(r['kind'] for r in rows if r['id'] in manifest['repeat_sample']) == {'fix':15, 'feature':5, 'test_generation':10}
    assert Counter(s['round'] for s in slots) == {1:180, 2:60, 3:60}
    assert len({s['directory'] for s in slots}) == len(slots)
    pairs = defaultdict(list)
    for s in slots:
        pairs[s['pair_id']].append(s)
    assert all(len(p) == 2 and {s['arm'] for s in p} == {'react','full'} and len({s['shard'] for s in p}) == 1 for p in pairs.values())
    assert all(a['pair_id'] == b['pair_id'] for a,b in zip(slots[::2], slots[1::2]))
    for round_no, count in ((1,90),(2,30),(3,30)):
        r = [s for s in slots if s['round'] == round_no]
        assert sum(s['arm'] == 'react' for s in r[::2]) == count//2
    assert len(manifest['local_optional_schedule']) == 180
