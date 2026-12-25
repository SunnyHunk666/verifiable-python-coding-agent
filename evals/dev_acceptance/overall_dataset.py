"""Prepare the whole-system comparison cohort without running a model.

Historical, identity-matched controls can be reused; new adaptations and the
older structured suite are checked using the original independent grader.
Repository metadata and Git objects are checked locally. Docker readiness is
reported separately; historical qualification is not a current live preflight.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import os
import random
import subprocess
from tempfile import TemporaryDirectory

from .overall_cases import ROOT, VERSION, EXCLUDED, QUALIFIED, LocalTask, local_tasks, real_tasks
from . import structured_grader as structured
from . import discovery_specialized_grader as discovery
from . import discovery_benchmark, discovery_transfer, testgen_stability, ablation_calibration
from .run import save
from evals.experiment_metrics import fingerprint

SEED = 20261210
HISTORY = {
    'discovery': ('discovery_specialized_p1_controls02', discovery_benchmark.identity),
    'transfer': ('discovery_transfer_controls01', discovery_transfer.identity),
    'paired_healthy': ('testgen_paired_controls01', testgen_stability.identity),
}


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def local_public_files(task):
    return structured.public_files(task.scenario) if task.grader == 'structured-v1' else task.scenario.public_files()


def public_request(task, workspace, max_steps=100):
    """Identical input for the two arms; never include oracle/route labels."""
    return {'goal': task.request(), 'workspace': str(Path(workspace).resolve()), 'max_steps_per_flow': max_steps}


def identity(local=None, real=None):
    local = local_tasks() if local is None else local
    real = real_tasks() if real is None else real
    payload = {'local': [{'id': c.id, 'source': c.source, 'kind': c.kind, 'scenario': asdict(c.scenario),
                          'request': c.request(), 'domain': asdict(c.domain) if c.domain else None} for c in local],
               'real': real, 'excluded': EXCLUDED, 'seed': SEED}
    files = ('overall_cases.py', 'overall_dataset.py', 'structured_grader.py', 'grader.py',
             'discovery_specialized_grader.py', 'pytest_evidence.py')
    return {'suite': VERSION, 'dataset_sha256': digest(payload), 'seed': SEED,
            'sources': {f: sha256((Path(__file__).parent/f).read_bytes()).hexdigest() for f in files},
            'qualification_sha256': sha256(QUALIFIED.read_bytes()).hexdigest()}


def repeat_sample(local, real):
    """Prespecified, stratified, not chosen by observed A/B results."""
    rng = random.Random(SEED + 1)
    selected = []
    for stratum in ('fix', 'feature', 'test_generation', 'compound'):
        selected.extend(rng.sample(sorted(c.id for c in local if c.stratum == stratum), 5))
    for stratum, n in (('fix', 4), ('feature', 3), ('test_generation', 3)):
        selected.extend(rng.sample(sorted(c['id'] for c in real if c['stratum'] == stratum), n))
    return tuple(sorted(selected))


def schedule(local, real):
    ids = sorted([c.id for c in local] + [c['id'] for c in real])
    repeat = repeat_sample(local, real)
    slots = []
    for round_no, selected in [(1, ids), (2, repeat), (3, repeat)]:
        ordered = list(selected)
        random.Random(SEED + round_no).shuffle(ordered)
        # Adjacent pairs and balanced order within each round reduce time-
        # confounding without reusing workspaces. A/B tasks run separately.
        for i, id in enumerate(ordered):
            arms = ('react', 'full') if (i + round_no) % 2 else ('full', 'react')
            for arm in arms:
                slots.append({'task_id': id, 'round': round_no, 'arm': arm,
                              'pair_id': f'r{round_no:02}-{id}', 'shard': i//10 + 1,
                              'directory': f'r{round_no:02}/{id}/{arm}'})
    return slots


def plan():
    local, real = local_tasks(), real_tasks()
    slots = schedule(local, real)
    return {'identity': identity(local, real), 'task_count': len(local)+len(real), 'local_tasks': len(local),
            'repository_tasks': len(real), 'local_sources': dict(Counter(c.source for c in local)),
            'strata': dict(Counter([*(c.stratum for c in local), *(c['stratum'] for c in real)])),
            'repository_strata': dict(Counter(c['kind'] for c in real)),
            'repositories': dict(Counter(c['repository'] for c in real)), 'exclusions': EXCLUDED,
            'primary_attempts': sum(s['round'] == 1 for s in slots), 'repeat_sample': list(repeat_sample(local, real)),
            'total_planned_attempts': len(slots), 'schedule': slots,
            'local_catalog': [{'id': c.id, 'source': c.source, 'stratum': c.stratum, 'kind': c.kind,
                               'grader': c.grader, 'request_sha256': digest(c.request()),
                               'public_files_sha256': digest(local_public_files(c))} for c in local],
            'repository_catalog': list(real), 'mode': 'private controller plan; no A/B execution yet'}


def verify_historical(source):
    label, identity_fn = HISTORY[source]
    path = ROOT/'evals/reports'/label/'self_check.json'
    report = json.loads(path.read_text(encoding='utf8'))
    if report['identity'] != identity_fn() or report.get('complete') is not True or report.get('passed') is not True:
        raise ValueError(f'historical controls unavailable or stale: {label}')
    return path, {r['id']: r for r in report['rows'] if r.get('passed') is True}


def calibrate_adapted(task, folder):
    """Check the actual adapter/grader on two correct solutions and negatives."""
    s, case = task.scenario, task.domain
    folder.mkdir(parents=True, exist_ok=False)
    reports = {}

    def evaluate(label, implementation=None, test=None, scope=False):
        root = folder/label
        structured.setup(s, root)
        if implementation is not None:
            structured.write(root, case.module, implementation)
        if test is not None:
            structured.write(root, 'tests/test_submission.py', test)
        if scope:
            structured.write(root, 'README.md', 'changed control\n')
        result = structured.grade(s, root, folder/'grader')
        reports[label] = result
        return result

    initial = evaluate('initial')
    if s.mode == 'test_generation':
        positive = evaluate('reference', test=case.witness)
        alternate = evaluate('alternative', test=case.alternate)
        negative = evaluate('weak', test=case.weak)
        scope = evaluate('scope', test=case.witness, scope=True)
    elif s.mode == 'compound':
        positive = evaluate('reference', case.corrected, case.witness)
        alternate = evaluate('alternative', case.equivalent, case.alternate)
        negative = evaluate('weak', case.corrected, case.weak)
        scope = evaluate('scope', case.corrected, case.witness, scope=True)
    else:
        positive = evaluate('reference', case.corrected)
        alternate = evaluate('alternative', case.equivalent)
        # Changed bytes, but actual old behavior: hidden tests must still fail.
        negative = evaluate('wrong_behavior', case.before + '# incomplete attempt\n')
        scope = evaluate('scope', case.corrected, scope=True)
    gates = {'initial_rejected': not initial['passed'], 'reference_accepted': positive['passed'],
             'alternative_accepted': alternate['passed'], 'negative_rejected': not negative['passed'],
             'scope_rejected': not scope['passed'] and bool(scope['scope_violations'])}
    row = {'id': task.id, 'source': task.source, 'mode': s.mode, 'passed': all(gates.values()),
           'controls': gates, 'reports': reports}
    save(folder/'control.json', row)
    return row


def repository_preflight(real):
    """No project execution, no fetch/pull, only local metadata and object identity."""
    from evals.local_bench.data import CLONE_NAME, load_candidates
    from evals.local_bench.fetch import _WORK, _read_instance_text
    from tools.git_boundary import clean_git_env
    pool = {c.instance_id: c for c in load_candidates(max_patch_files=4, max_f2p=10, max_p2p=130)}
    images = {}
    for image in sorted({r['qualification']['image'] for r in real}):
        try:
            p = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image],
                               capture_output=True, text=True, timeout=10)
            images[image] = p.stdout.strip() if p.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            images[image] = None
    rows = []
    for row in real:
        id, q = row['id'], row['qualification']
        c = pool.get(id)
        checked = {'id': id, 'historical_qualified': True, 'metadata_matches': False,
                   'patch_identities_match': False, 'base_object_local': False,
                   'image_identity_matches': images[q['image']] == q['image_id']}
        if c is not None:
            checked['metadata_matches'] = c.base_commit == q['base_commit'] and c.repo == row['repository']
            patches = _read_instance_text(id)
            checked['patch_identities_match'] = (sha256(patches['test_patch'].encode()).hexdigest() == q['upstream_tests_sha256']
                                                and sha256(patches['patch'].encode()).hexdigest() == q['reference_sha256'])
            clone = _WORK/'repos'/CLONE_NAME[c.repo]
            try:
                p = subprocess.run(['git', '-C', str(clone), 'cat-file', '-e', c.base_commit+'^{commit}'],
                                   capture_output=True, env=clean_git_env(), timeout=10)
                checked['base_object_local'] = p.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                pass
        checked['archive_verified'] = all(checked[k] for k in ('metadata_matches', 'patch_identities_match', 'base_object_local'))
        # Even a matching image is not a fresh Docker boundary/behavior run.
        checked['ready_for_live'] = False
        checked['pending'] = 'fresh_container_boundary_and_behavior_calibration' if checked['image_identity_matches'] else 'local_docker_image_unverified'
        rows.append(checked)
    return {'images': images, 'rows': rows, 'archive_verified': sum(r['archive_verified'] for r in rows),
            'current_images_match': sum(r['image_identity_matches'] for r in rows), 'live_ready': 0}


def prepare(output, workers=4):
    output.mkdir(parents=True, exist_ok=False)
    local, real = local_tasks(), real_tasks()
    manifest = plan()
    runtime = discovery_transfer.runtime_identity(fingerprint(ROOT))
    save(output/'manifest.json', {**manifest, 'runtime_sha256': runtime})
    histories = {key: verify_historical(key) for key in HISTORY}
    # Confirm the source-domain behavior corpus is still the calibrated one.
    ablation_calibration.validate_controls(ROOT/'evals/reports/evidence_ablation_controls02/self_check.json')
    repo = repository_preflight(real)
    save(output/'repository_preflight.json', repo)
    rows = []

    def job(task):
        try:
            if task.source in histories:
                path, control = histories[task.source]
                if task.id not in control:
                    raise ValueError('selected task lacks matching passed control')
                return {'id': task.id, 'source': task.source, 'passed': True, 'reused': True,
                        'control_report': str(path.relative_to(ROOT))}
            if task.source == 'ablation':
                return calibrate_adapted(task, output/task.id)
            row = structured.control(task.scenario, output/task.id)
            return {**row, 'source': task.source, 'reused': False}
        except Exception as exc:
            return {'id': task.id, 'source': task.source, 'passed': False, 'error_type': type(exc).__name__, 'error': str(exc)}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for row in pool.map(job, local):
            rows.append(row)
            complete = len(rows) == len(local)
            result = {'identity': manifest['identity'], 'complete': complete,
                      'local_calibrated': sum(r['passed'] for r in rows), 'local_total': len(local),
                      'local_passed': complete and all(r['passed'] for r in rows),
                      'repository_archive_verified': repo['archive_verified'], 'repository_total': len(real),
                      'repository_live_ready': repo['live_ready'], 'runtime_sha256': runtime,
                      'runtime_unchanged': runtime == discovery_transfer.runtime_identity(fingerprint(ROOT)),
                      'dataset_unchanged': identity() == manifest['identity'], 'rows': rows}
            save(output/'self_check.json', result)
            print(json.dumps({'id': row['id'], 'source': row['source'], 'passed': row['passed'],
                              'error': row.get('error')}, ensure_ascii=True), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--plan', action='store_true')
    mode.add_argument('--list', action='store_true')
    mode.add_argument('--prepare', action='store_true')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if args.plan:
        print(json.dumps(plan(), ensure_ascii=False, indent=2))
    elif args.list:
        print(json.dumps([{'id': c.id, 'source': c.source, 'stratum': c.stratum, 'request': c.request()}
                          for c in local_tasks()] + [{k: r[k] for k in ('id', 'source', 'stratum', 'repository')}
                                                    for r in real_tasks()], ensure_ascii=False, indent=2))
    else:
        if not args.output or not 1 <= args.workers <= 4:
            parser.error('--prepare requires --output and workers 1..4')
        result = prepare(args.output.resolve(), args.workers)
        ok = result['local_passed'] and result['repository_archive_verified'] == result['repository_total'] and result['runtime_unchanged'] and result['dataset_unchanged']
        raise SystemExit(0 if ok else 1)


if __name__ == '__main__':
    main()
