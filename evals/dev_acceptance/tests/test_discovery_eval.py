"""Calibrate discovery scoring with positive, negative and historical evidence."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from evals.dev_acceptance.discovery_eval import score_discovery, summarize_discovery
from evals.dev_acceptance.structured_cases import SCENARIOS
from evals.dev_acceptance.structured_grader import setup, oracle, grade


def find(case_id):
    return next(s for s in SCENARIOS if s.id == case_id)


def sample(test=False):
    s = find('transfer-tests-csv-escaping' if test else 'structured-fix-csv-discovery')
    flow = 'test_generation' if test else 'bugfix'
    subject = s.case.module
    destination = 'tests/test_alternative.py' if test else subject
    tasks = [dict(workflow='discovery', operation='read', target_file='', depends_on=[]),
             dict(workflow=flow, operation='create' if test else 'modify', target_file='', depends_on=[0]),
             dict(workflow='verification', operation='read', target_file='', depends_on=[1])]
    if test:
        tasks[0]['target_file'] = subject
        tasks[1]['test_subjects'] = [{'file': subject}]
    route = {'decision': {'kind': 'goal', 'spec': {'workspace_root': 'D:/example/workspace',
              'write_scope': [], 'read_scope': ['.'], 'acceptance': 'tests', 'plan': {'tasks': tasks}}}}
    receipt = {'step_id': 0, 'workflow': 'discovery', 'write_paths': [destination],
               'inspected': [subject], 'evidence': 'Located the relevant source.'}
    delivered = {'step_id': 1, 'workflow': flow, 'changed_artifacts': [destination]}
    agent = {'outcome': 'done', 'plan_progress': {'receipts': {'0': receipt, '1': delivered}}}
    trace = [{'tool_calls': [{'name': 'read', 'arguments': {'path': subject}, 'is_error': False},
                            {'name': 'complete_task', 'arguments': {'step_id': 0, 'write_paths': [destination]},
                             'is_error': False, 'step_receipt': deepcopy(receipt)}]}]
    return s, route, agent, trace, {'changed': [destination]}


def parts(args):
    s, route, agent, trace, grade = args
    return route['decision']['spec']['plan']['tasks'], agent['plan_progress']['receipts'], trace[0]['tool_calls']


@pytest.mark.parametrize('test', [False, True])
def test_valid_discovery_and_flexible_test_destination(test):
    args = sample(test)
    r = score_discovery(*args)
    assert r['route_match'] and r['registration_passed'] and r['delivery_passed'] and r['end_to_end_passed']
    if test:
        parts(args)[0][0]['target_file'] = ''
        assert score_discovery(*args)['end_to_end_passed']


@pytest.mark.parametrize('target', ['csv.reader', 'export_rows.py', 'missing.py'])
def test_pathless_route_must_not_guess_an_unmentioned_file(target):
    args = sample(); tasks, _, _ = parts(args)
    tasks[0]['target_file'] = target
    r = score_discovery(*args)
    assert r['route_match'] is False and r['end_to_end_passed'] is False
    assert 'unexpected_discovery_subject' in {e['code'] for e in r['route_errors']}
    # New measurement must not change the legacy worker's execution decision.
    assert r['route_diagnostics']['execution_gate_matches'] is True


@pytest.mark.parametrize('mutation,error', [
    ('dependency', 'missing_discovery_dependency'), ('missing', 'missing_required_discovery'),
    ('orphan', 'orphan_discovery'), ('write', 'discovery_mutates')])
def test_malformed_discovery_route(mutation, error):
    args = sample(); tasks, _, _ = parts(args)
    if mutation == 'dependency': tasks[1]['depends_on'] = []
    if mutation == 'missing': tasks.pop(0)
    if mutation == 'orphan': tasks.insert(0, deepcopy(tasks[0]))
    if mutation == 'write': tasks[0]['operation'] = 'modify'
    result = score_discovery(*args)
    assert not result['route_match']
    assert error in {e['code'] for e in result['route_errors']}


def test_wrong_test_subject_and_unrelated_hint():
    args = sample(True); tasks, _, _ = parts(args)
    tasks[1]['test_subjects'] = [{'file': 'csv_fields.py'}, {'file': 'unrelated.py'}]
    tasks[0]['target_file'] = 'tests/test_existing.py'
    assert not score_discovery(*args)['route_match']


def test_independent_behavioral_grader_accepts_an_alternative_test_filename(tmp_path):
    args = sample(True)
    case = args[0]
    workspace = tmp_path/'workspace'
    setup(case, workspace)
    oracle(case, workspace)
    (workspace/'tests/test_submission.py').rename(workspace/'tests/test_alternative.py')
    judged = grade(case, workspace, tmp_path/'grader')
    assert judged['passed']
    assert score_discovery(*args[:4], judged)['end_to_end_passed']


@pytest.mark.parametrize('test,paths,error', [
    (False, ['tests/test_existing.py'], 'wrong_implementation_location'),
    (False, ['missing.py'], 'wrong_implementation_location'),
    (False, ['export_rows.py', 'export_rows.py'], 'duplicate_write_paths'),
    (False, ['../export_rows.py'], 'invalid_or_missing_write_paths'),
    (False, ['D:/example/workspace/export_rows.py'], 'invalid_or_missing_write_paths'),
    (True, ['tests/test_existing.py'], 'invalid_test_destination'),
    (True, ['test_root.py'], 'invalid_test_destination'),
    (True, ['csv_fields.py'], 'invalid_test_destination')])
def test_wrong_registration_target(test, paths, error):
    args = sample(test); _, receipts, calls = parts(args)
    receipts['0']['write_paths'] = paths
    calls[1]['step_receipt'] = deepcopy(receipts['0'])
    r = score_discovery(*args)
    assert r['route_match'] is True and r['registration_passed'] is False
    assert error in r['steps'][0]['errors']


@pytest.mark.parametrize('fault', ['no_receipt', 'false_receipt_read', 'no_trace_receipt', 'read_failed', 'read_missing', 'read_after', 'reopen'])
def test_receipts_require_observed_reads_in_current_step(fault):
    args = sample(); _, receipts, calls = parts(args)
    if fault == 'no_receipt': receipts.pop('0')
    if fault == 'false_receipt_read':
        receipts['0']['inspected'] = []; calls[1]['step_receipt'] = deepcopy(receipts['0'])
    if fault == 'no_trace_receipt': calls[1].pop('step_receipt')
    if fault == 'read_failed': calls[0]['is_error'] = True
    if fault == 'read_missing': calls[0]['exists'] = False
    if fault == 'read_after': calls.reverse()
    if fault == 'reopen': calls.extend([{'name':'goal_complete','reopened_step':0}, deepcopy(calls[1])])
    r = score_discovery(*args)
    assert r['registration_passed'] is False and r['end_to_end_passed'] is False


@pytest.mark.parametrize('fault', ['missing', 'wrong_file', 'no_change'])
def test_registration_does_not_imply_delivery(fault):
    args = sample(); _, receipts, _ = parts(args)
    if fault == 'missing': receipts.pop('1')
    if fault == 'wrong_file': receipts['1']['changed_artifacts'] = ['other.py']
    if fault == 'no_change': args[4]['changed'] = []
    r = score_discovery(*args)
    assert r['registration_passed'] is True and r['delivery_passed'] is False and r['end_to_end_passed'] is False


def test_unknown_evidence_and_conditional_denominators():
    good = score_discovery(*sample())
    args = list(sample()); args[3] = None
    unknown = score_discovery(*args)
    assert unknown['registration_passed'] is None and unknown['end_to_end_passed'] is None
    args = sample(); parts(args)[0][0]['target_file'] = 'csv.reader'
    wrong = score_discovery(*args)
    summary = summarize_discovery([{'discovery': r} for r in (good, unknown, wrong)])
    assert summary['route_match']['numerator'] == 2
    assert summary['registration_given_valid_route'] == {'numerator':1,'denominator':1,'rate':1.,'unknown':1}
    assert summary['end_to_end'] == {'numerator':1,'denominator':2,'rate':.5,'unknown':1}


@pytest.mark.parametrize('fixture', json.loads((Path(__file__).resolve().parents[2] / 'data/discovery_eval_regressions.json').read_text(encoding='utf-8')), ids=lambda f:f['source'])
def test_archived_observation(fixture):
    r = score_discovery(find(fixture['id']), fixture['route'], fixture['agent'], fixture['trace'], fixture['grade'])
    assert r['status'] == fixture['status']
    if fixture['id'] == 'transfer-tests-csv-escaping':
        assert len(r['steps']) == 2 and all(s['registration_passed'] for s in r['steps'])
