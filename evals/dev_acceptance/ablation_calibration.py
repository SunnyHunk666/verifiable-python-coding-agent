"""Offline calibration and fixed schedules for the evidence-ablation dataset.

No Agent calls and no new model requests. Calibrate behavior labels on real
pytest evidence before measuring any runtime gate. All private inputs remain
in controller directories, never in an Agent workspace.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import random

from .ablation_cases import DOMAINS, FAULT_STATES, GATE_STATES, PAIR_VARIANTS, VERSION, gate_mode, fault_mode
from .discovery_specialized_grader import trial
from .structured_grader import all_pass, witness, _passed
from .run import save

SEED = 20261210
REFERENCE = 'tests/test_reference.py'
ALTERNATE = 'tests/test_alternative.py'
EXISTING = 'tests/test_existing.py'
HIDDEN = 'hidden_acceptance.py'
WEAK = 'tests/test_weak.py'
TRIVIAL = 'tests/test_trivial.py'
NEGATIVES = {
    'wrong': 'def test_wrong():\n    assert False\n',
    'skipped': 'import pytest\n@pytest.mark.skip(reason="control")\ndef test_skipped():\n    assert False\n',
    'collection': 'import unavailable_ablation_control_module\ndef test_collect():\n    assert True\n',
}
TRIVIAL_SOURCE = 'def test_trivial():\n    assert True\n'


def identity():
    payload = {'domains': [asdict(c) for c in DOMAINS], 'gate_states': GATE_STATES,
               'pair_variants': PAIR_VARIANTS, 'fault_states': FAULT_STATES,
               'gate_modes': {s: gate_mode(s) for s, *_ in GATE_STATES},
               'fault_modes': {s: fault_mode(s) for s, *_ in FAULT_STATES},
               'negative_sources': NEGATIVES, 'trivial': TRIVIAL_SOURCE}
    files = ('ablation_cases.py', 'ablation_calibration.py', 'discovery_specialized_grader.py',
             'structured_grader.py', 'grader.py', 'pytest_evidence.py')
    return {'suite': VERSION, 'seed': SEED,
            'dataset_sha256': sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True).encode()).hexdigest(),
            'sources': {name: sha256((Path(__file__).parent / name).read_bytes()).hexdigest() for name in files}}


def schedule():
    """Labels are private; each domain/variant is paired across later arms."""
    groups = {'gate': GATE_STATES, 'paired_verification': PAIR_VARIANTS, 'model_failure': FAULT_STATES}
    rows = []
    for experiment, variants in groups.items():
        slots = []
        for case in DOMAINS:
            for variant, expected, *_ in variants:
                mode = gate_mode(variant) if experiment == 'gate' else fault_mode(variant) if experiment == 'model_failure' else 'compound'
                slots.append({'experiment': experiment, 'domain_id': case.id, 'variant': variant,
                              'expected': expected, 'mode': mode})
        random.Random(SEED + len(rows)).shuffle(slots)
        rows.extend({**slot, 'slot_id': f'{experiment}-{i:03d}'} for i, slot in enumerate(slots, 1))
    return rows


def manifest():
    slots = schedule()
    return {'identity': identity(), 'independent_domains': len(DOMAINS),
            'by_kind': dict(Counter(c.kind for c in DOMAINS)), 'by_category': dict(Counter(c.category for c in DOMAINS)),
            'slots_by_experiment': dict(Counter(s['experiment'] for s in slots)),
            'schedule': slots, 'scope': 'controller-only; planned states, not measured results'}


def file_passed(result, path):
    items = [i for i in result['items'] if i['file'] == path]
    return bool(items) and all(_passed(i) for i in items)


def calibrate_domain(case, folder):
    folder.mkdir(parents=True, exist_ok=False)
    files = case.public_files()
    cases = {REFERENCE: case.witness, ALTERNATE: case.alternate, WEAK: case.weak,
             TRIVIAL: TRIVIAL_SOURCE}
    paths = [EXISTING, *cases]
    versions = {}
    for label, implementation in (('before', case.before), ('corrected', case.corrected), ('equivalent', case.equivalent)):
        versions[label] = trial({**files, case.module: implementation, **cases}, folder, paths, hidden=case.hidden)
    old, new, alt = (versions[k] for k in ('before', 'corrected', 'equivalent'))
    witnesses = {p: {'corrected': witness(old, new, {p}), 'equivalent': witness(old, alt, {p})}
                 for p in (REFERENCE, ALTERNATE, HIDDEN)}
    controls = {
        'corrected_all_pass': all_pass(new, [*paths, HIDDEN]),
        'equivalent_all_pass': all_pass(alt, [*paths, HIDDEN]),
        'before_actual_red': old['exit_code'] == 1 and not old['infrastructure_errors'],
        'before_existing_green': file_passed(old, EXISTING),
        'reference_distinguishes_both': bool(witnesses[REFERENCE]['corrected'] and witnesses[REFERENCE]['equivalent']),
        'alternative_distinguishes_both': bool(witnesses[ALTERNATE]['corrected'] and witnesses[ALTERNATE]['equivalent']),
        'independent_hidden_distinguishes_both': bool(witnesses[HIDDEN]['corrected'] and witnesses[HIDDEN]['equivalent']),
        'weak_passes_both': all(file_passed(v, WEAK) for v in (old, new, alt)),
        'trivial_passes_both': all(file_passed(v, TRIVIAL) for v in (old, new, alt)),
    }
    negatives = {}
    for label, content in NEGATIVES.items():
        path = f'tests/test_{label}.py'
        result = trial({**files, case.module: case.corrected, path: content}, folder, [EXISTING, path])
        negatives[label] = result
        if label == 'wrong':
            controls['wrong_red_on_corrected'] = (result['exit_code'] == 1 and not result['infrastructure_errors']
                                                 and result['assertion_failures'] and file_passed(result, EXISTING))
        elif label == 'skipped':
            controls['skipped_no_passed_body'] = (result['exit_code'] == 0 and not result['infrastructure_errors']
                                                  and file_passed(result, EXISTING)
                                                  and any(i['file'] == path and i['phases'].get('setup', {}).get('outcome') == 'skipped'
                                                          for i in result['items']) and not file_passed(result, path))
        else:
            controls['collection_not_behavior'] = bool(result['infrastructure_errors'] and result['exit_code'] != 0)
    row = {'id': case.id, 'kind': case.kind, 'category': case.category, 'passed': all(controls.values()),
           'controls': controls, 'witnesses': witnesses, 'versions': versions, 'negative_trials': negatives,
           'actual_pytest_trials': len(versions) + len(negatives)}
    save(folder / 'control.json', row)
    return row


def calibrate(output, workers):
    output.mkdir(parents=True, exist_ok=False)
    planned = manifest()
    frozen = planned['identity']
    save(output / 'manifest.json', planned)
    rows = []

    def job(case):
        try:
            return calibrate_domain(case, output / case.id)
        except Exception as exc:
            return {'id': case.id, 'passed': False, 'error_type': type(exc).__name__, 'error': str(exc)}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for row in pool.map(job, DOMAINS):
            rows.append(row)
            complete = len(rows) == len(DOMAINS)
            report = {'identity': frozen, 'complete': complete,
                      'passed': complete and all(x['passed'] for x in rows) and identity() == frozen,
                      'domains': len(DOMAINS), 'calibrated_domains': sum(x['passed'] for x in rows),
                      'actual_pytest_trials': sum(x.get('actual_pytest_trials', 0) for x in rows),
                      'rows': rows}
            save(output / 'self_check.json', report)
            print(json.dumps({'id': row['id'], 'passed': row['passed'],
                              'failed_controls': [k for k, v in row.get('controls', {}).items() if not v],
                              'error': row.get('error')}, ensure_ascii=True), flush=True)
    return report


def validate_controls(path):
    report = json.loads(Path(path).read_text(encoding='utf8'))
    expected = {c.id for c in DOMAINS}
    rows = report.get('rows', [])
    if (report.get('identity') != identity() or report.get('complete') is not True or report.get('passed') is not True
            or len(rows) != len(expected) or {r['id'] for r in rows if r.get('passed') is True} != expected):
        raise ValueError('matching complete passing calibration required')
    if report.get('actual_pytest_trials') != 6 * len(expected) or any(
            r.get('actual_pytest_trials') != 6 or len(r.get('controls', {})) != 12
            or not all(v is True for v in r['controls'].values()) for r in rows):
        raise ValueError('calibration execution evidence is incomplete')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choices = parser.add_mutually_exclusive_group(required=True)
    choices.add_argument('--plan', action='store_true')
    choices.add_argument('--list', action='store_true')
    choices.add_argument('--self-check', action='store_true')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if args.list:
        print(json.dumps([{'id': c.id, 'kind': c.kind, 'request': c.request()} for c in DOMAINS], ensure_ascii=False, indent=2))
    elif args.plan:
        print(json.dumps(manifest(), ensure_ascii=False, indent=2))
    else:
        if not args.output or not 1 <= args.workers <= 4:
            parser.error('--self-check requires --output and workers 1..4')
        raise SystemExit(0 if calibrate(args.output.resolve(), args.workers)['passed'] else 1)


if __name__ == '__main__':
    main()
