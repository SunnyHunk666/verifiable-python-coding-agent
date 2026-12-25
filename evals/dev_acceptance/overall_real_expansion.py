"""Repository-first whole-system comparison: a larger frozen real cohort.

This supersedes the proposed 30-repository pilot, not its archived report.
No API calls, no repository executions, no changes to runtime or graders.
Only historical ordinary functional qualifications and local identities are
checked here; current Docker-boundary/behavior calibration is still required.
"""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import random

from .overall_cases import ROOT, QUALIFIED, REAL_IDS, local_tasks
from .overall_dataset import identity as local_identity, repository_preflight, digest
from .discovery_transfer import runtime_identity
from .run import save
from evals.experiment_metrics import fingerprint

VERSION = 'whole-agent-repository-first-v2'
SEED = 20261210

# Fixed reasons before any A/B measurements. Retain related ordinary features
# that differ in behavior, but avoid near-duplicate plugin/API follow-ups and
# environment/lifecycle-focused cases for the main functional cohort.
EXCLUDED = {
    'pytest-dev__pytest-7982': 'filesystem-link collection boundary',
    'pytest-dev__pytest-8250': 'process fault-handler and runtime environment behavior',
    'pytest-dev__pytest-8365': 'platform-specific temporary-directory path behavior',
    'pytest-dev__pytest-10115': 'dependency maintenance rather than a focused public behavior change',
    'pytest-dev__pytest-10893': 'runtime-version-specific temporary-directory cleanup',
    'pytest-dev__pytest-7500': 'platform-dependent temporary-directory cleanup',
    'pytest-dev__pytest-8447': 'related plugin path API issue; keep 9279',
    'pytest-dev__pytest-9475': 'follow-up to the deselected API feature; keep 9133',
    'pytest-dev__pytest-10442': 'temporary directory lifecycle and retention',
}


def expanded_repository_tasks():
    qualified = json.loads(QUALIFIED.read_text(encoding='utf8'))['cases']
    if len(qualified) != 99 or set(EXCLUDED) - set(qualified):
        raise ValueError('qualification pool no longer matches the frozen selection')
    rows = []
    for id, rec in sorted(qualified.items()):
        if id in EXCLUDED:
            continue
        kind = rec['task'][0]
        if (rec['before'].get('FAILED', 0) < 1 or rec['reference'].get('FAILED', 0)
                or not rec['reference'].get('PASSED', 0)):
            raise ValueError(f'historical behavior control missing: {id}')
        rows.append({'id': id, 'repository': id.split('__')[0]+'/'+id.split('__')[1].rsplit('-', 1)[0],
                     'kind': kind, 'stratum': kind, 'source': 'swe_repository' if kind == 'fix' else 'swe_derived',
                     'qualification': rec})
    if (len(rows) != 90 or not set(REAL_IDS) <= {r['id'] for r in rows}
            or Counter(r['kind'] for r in rows) != {'fix':45, 'feature':14, 'test_generation':31}):
        raise ValueError('expanded repository cohort changed')
    return tuple(rows)


def repeat_sample(rows):
    rng = random.Random(SEED+2)
    result = []
    for kind, n in (('fix', 15), ('feature', 5), ('test_generation', 10)):
        result.extend(rng.sample(sorted(r['id'] for r in rows if r['kind'] == kind), n))
    return tuple(sorted(result))


def pair_slots(task_ids, round_no, *, cohort):
    ordered = list(sorted(task_ids))
    random.Random(SEED+round_no+(100 if cohort == 'local_supplement' else 0)).shuffle(ordered)
    for i, id in enumerate(ordered):
        order = ('react', 'full') if (i+round_no)%2 else ('full', 'react')
        for arm in order:
            yield {'cohort': cohort, 'task_id': id, 'round': round_no, 'arm': arm,
                   'pair_id': f'{cohort}/r{round_no:02}/{id}', 'shard': i//10+1,
                   'directory': f'{cohort}/r{round_no:02}/{id}/{arm}'}


def schedule(rows):
    ids = [r['id'] for r in rows]
    repeat = repeat_sample(rows)
    return [slot for n, members in ((1, ids), (2, repeat), (3, repeat))
            for slot in pair_slots(members, n, cohort='repository_primary')]


def plan():
    rows = expanded_repository_tasks()
    local = local_tasks()
    slots = schedule(rows)
    local_slots = list(pair_slots([c.id for c in local], 1, cohort='local_supplement'))
    payload = {'repository': rows, 'excluded': EXCLUDED, 'local_supplement_identity': local_identity(),
               'seed': SEED, 'schedule': slots, 'local_optional_schedule': local_slots}
    return {'suite': VERSION, 'seed': SEED, 'dataset_sha256': digest(payload),
            'qualification_sha256': sha256(QUALIFIED.read_bytes()).hexdigest(),
            'source_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
            'historical_pool': 99, 'repository_primary_tasks': len(rows), 'local_supplement_tasks': len(local),
            'previous_repository_cohort_retained': len(REAL_IDS), 'new_repository_tasks': len(rows)-len(REAL_IDS),
            'repository_strata': dict(Counter(r['kind'] for r in rows)),
            'repositories': dict(Counter(r['repository'] for r in rows)),
            'primary_attempts': sum(s['round'] == 1 for s in slots),
            'repeat_sample': list(repeat_sample(rows)), 'repository_total_planned_attempts': len(slots),
            'optional_local_attempts': len(local_slots), 'repository_catalog': list(rows),
            'local_supplement_ids': [c.id for c in local], 'exclusions': EXCLUDED,
            'local_supplement_identity': local_identity(), 'schedule': slots,
            'local_optional_schedule': local_slots, 'mode': 'controller-only plan; no Agent runs'}


def prepare(output):
    output.mkdir(parents=True, exist_ok=False)
    manifest = plan()
    runtime = runtime_identity(fingerprint(ROOT))
    save(output/'manifest.json', {**manifest, 'runtime_sha256': runtime})
    path = ROOT/'evals/reports/whole_agent_dataset01/self_check.json'
    previous = json.loads(path.read_text(encoding='utf8'))
    if (previous['identity'] != local_identity() or previous['local_passed'] is not True
            or previous['local_calibrated'] != 90 or previous['runtime_sha256'] != runtime):
        raise ValueError('local supplement calibration no longer matches')
    preflight = repository_preflight(expanded_repository_tasks())
    save(output/'repository_preflight.json', preflight)
    result = {'suite': VERSION, 'dataset_sha256': manifest['dataset_sha256'],
              'repository_primary_tasks': manifest['repository_primary_tasks'],
              'repository_archive_verified': preflight['archive_verified'],
              'repository_current_images_match': preflight['current_images_match'],
              'repository_live_ready': preflight['live_ready'],
              'local_supplement_calibrated': previous['local_calibrated'],
              'local_control_report': str(path.relative_to(ROOT)),
              'runtime_sha256': runtime, 'runtime_unchanged': runtime == runtime_identity(fingerprint(ROOT)),
              'dataset_unchanged': plan()['dataset_sha256'] == manifest['dataset_sha256'],
              'complete': True, 'model_calls': 0}
    save(output/'preparation.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--list', action='store_true')
    modes.add_argument('--plan', action='store_true')
    modes.add_argument('--prepare', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.list:
        print(json.dumps([{k:r[k] for k in ('id','repository','kind','source')} for r in expanded_repository_tasks()], indent=2))
    elif args.plan:
        print(json.dumps(plan(), ensure_ascii=False, indent=2))
    else:
        if args.output is None:
            parser.error('--prepare requires --output')
        result = prepare(args.output.resolve())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result['repository_archive_verified'] == result['repository_primary_tasks']
                         and result['runtime_unchanged'] and result['dataset_unchanged'] else 1)


if __name__ == '__main__':
    main()
