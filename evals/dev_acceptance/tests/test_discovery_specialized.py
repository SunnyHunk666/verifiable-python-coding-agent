from collections import Counter
from copy import deepcopy
from pathlib import Path
import json

import pytest

from evals.dev_acceptance import discovery_benchmark as bench
from evals.dev_acceptance.discovery_cases import DISCOVERY_CASES
from evals.dev_acceptance.discovery_specialized_eval import score, synthetic_evidence
from evals.dev_acceptance.discovery_specialized_grader import registration_errors, test_path as allowed_test_path, module_path
from evals.dev_acceptance.structured_cases import SCENARIOS


def find(id):return next(c for c in DISCOVERY_CASES if c.id==id)


def test_dataset_balance_public_private_boundary(tmp_path):
    assert len(SCENARIOS)==30
    assert len({c.id for c in DISCOVERY_CASES})==15
    assert not {c.id for c in DISCOVERY_CASES}&{c.id for c in SCENARIOS}
    assert Counter(c.category for c in DISCOVERY_CASES)==dict.fromkeys(('pathless_fix','pathless_feature','distractor','test_destination','compound'),3)
    for c in DISCOVERY_CASES:
        public=c.public_files();request=bench.public_request(c,tmp_path,100)
        assert len(public)>=8 and 'hidden_acceptance.py' not in public and 'tests/test_existing.py' in public
        assert set(request)=={'router','discovery_specialized','goal','public_specification','workspace','max_steps_per_flow'}
        assert c.request in request['goal'] and c.specification in request['goal']
        for stage in c.stages:
            assert not any(p in request['goal'] for p in stage.paths)
            if stage.named_subject:assert stage.subject in request['goal']
        for name,source in (*c.files,*c.reference,*c.alternative,('hidden.py',c.hidden),*(p for patch in c.mutants+c.equivalents for p in patch)):
            if name.endswith('.py'):compile(source,name,'exec')
        assert c.reference!=c.alternative


@pytest.mark.parametrize('case',DISCOVERY_CASES,ids=lambda c:c.id)
def test_synthetic_reference_and_alternative_receipts(case):
    for patch in (case.reference,case.alternative):
        r=score(case,*synthetic_evidence(case,patch))
        assert r['route_match'] and r['registration_passed'] and r['delivery_passed'] and r['end_to_end_passed']
        assert len(r['steps'])==len(case.stages)


def test_new_module_path_flexible_and_public_scope():
    case=find('discovery-feature-new-helper');stage=case.stages[0];baseline=case.public_files()
    assert module_path('helpers/another_name.py',baseline,'helpers')
    assert not registration_errors(stage,['helpers/another_name.py'],baseline)
    for p in ('helpers/common.py','helpers/setup.py','helpers/__init__.py','helpers/nested/new.py','other.py','helpers/class.py','../helpers/new.py'):
        assert registration_errors(stage,[p],baseline)
    assert registration_errors(stage,['helpers/a.py','helpers/b.py'],baseline)


def test_test_destination_alternative_suffix_nested_and_existing_protection():
    case=find('discovery-tests-window');baseline=case.public_files()
    assert allowed_test_path('tests/unit/another_test.py',baseline)
    assert allowed_test_path('tests/test_arbitrary.py',baseline)
    for p in ('tests/test_existing.py','metrics/window.py','test_root.py','tests/../test_escape.py','tests/.hidden/test_x.py'):
        assert not allowed_test_path(p,baseline)


@pytest.mark.parametrize('fault', ['fake_file','missing_dependency','missing_final_dependency','orphan','wrong_operation'])
def test_route_rejects_malformed_plan(fault):
    case=find('discovery-fix-shipping');route,agent,trace,grade=synthetic_evidence(case,case.reference)
    tasks=route['decision']['spec']['plan']['tasks']
    if fault=='fake_file':tasks[0]['target_file']='statistics.mean'
    if fault=='missing_dependency':tasks[1]['depends_on']=[]
    if fault=='missing_final_dependency':tasks[2]['depends_on']=[]
    if fault=='orphan':tasks.insert(0,deepcopy(tasks[0]))
    if fault=='wrong_operation':tasks[1]['operation']='create'
    assert score(case,route,agent,trace,grade)['route_match'] is False


def test_compound_stages_must_register_their_own_targets():
    case=find('discovery-compound-two-targets');route,agent,trace,grade=synthetic_evidence(case,case.reference)
    receipt=agent['plan_progress']['receipts']['2'];receipt['write_paths']=['orders/price.py']
    r=score(case,route,agent,trace,grade)
    assert r['route_match'] and not r['registration_passed']
    assert 'wrong_implementation_location' in r['steps'][1]['errors']
    assert r['steps'][0]['registration_passed']


def test_wrong_test_subject_and_unbound_subject_are_distinct():
    case=find('discovery-tests-active-score');route,agent,trace,grade=synthetic_evidence(case,case.reference)
    assert score(case,route,agent,trace,grade)['end_to_end_passed']
    route['decision']['spec']['plan']['tasks'][1]['test_subjects']=[{'file':'legacy/active.py'}]
    assert not score(case,route,agent,trace,grade)['route_match']


def test_read_evidence_must_be_within_discovery_stage():
    case=find('discovery-compound-fix-regression');route,agent,trace,grade=synthetic_evidence(case,case.reference)
    calls=trace[0]['tool_calls'];reads=[i for i,c in enumerate(calls) if c['name']=='read'];calls.pop(reads[-1])
    r=score(case,route,agent,trace,grade)
    assert r['steps'][0]['registration_passed'] and not r['steps'][1]['registration_passed']


def test_new_module_requires_observed_directory_list():
    case=find('discovery-feature-new-helper');route,agent,trace,grade=synthetic_evidence(case,case.reference)
    trace[0]['tool_calls']=[c for c in trace[0]['tool_calls'] if c['name']!='ls']
    assert score(case,route,agent,trace,grade)['registration_passed'] is False


def test_unknown_trace_and_independent_audit_are_not_claimed_passed():
    case=find('discovery-fix-shipping');route,agent,trace,grade=synthetic_evidence(case,case.reference)
    assert score(case,route,agent,None,grade)['end_to_end_passed'] is None
    assert score(case,route,agent,trace,None)['delivery_passed'] is None
    grade['changed'].append('app.py');r=score(case,route,agent,trace,grade)
    assert r['registration_passed'] and not r['delivery_passed'] and r['unregistered_changes']==['app.py']


def test_native_windows_receipt_path_matches_posix_registration_without_permitting_escape():
    case=find('discovery-fix-shipping');route,agent,trace,grade=synthetic_evidence(case,case.reference)
    receipt=agent['plan_progress']['receipts']['1']
    receipt['changed_artifacts']=['shipping\\rates.py']
    assert score(case,route,agent,trace,grade)['end_to_end_passed'] is True
    receipt['changed_artifacts']=['..\\shipping\\rates.py']
    assert score(case,route,agent,trace,grade)['delivery_passed'] is False


def test_schedule_45_independent_workspaces():
    s=bench.schedule(DISCOVERY_CASES,3)
    assert len(s)==45 and len({slot['directory'] for slot in s})==45
    assert s==bench.schedule(DISCOVERY_CASES,3)
    assert all(len({slot['id'] for slot in s if slot['repeat_index']==r})==15 for r in (1,2,3))


def test_runner_reads_observations_and_grades_artifacts_without_model(tmp_path,monkeypatch):
    case=find('discovery-fix-shipping')
    def fake_worker(request_path,result,timeout):
        request=json.loads(request_path.read_text(encoding='utf8'));workspace=Path(request['workspace'])
        assert 'benchmark_route_contract' not in request and 'expected_writes' not in request
        for path,source in case.alternative:(workspace/path).write_text(source,encoding='utf8',newline='\n')
        route,agent,trace,_=synthetic_evidence(case,case.alternative,str(workspace))
        bench.save(result.parent/'route.json',route);bench.save(result.parent/'trace.json',trace)
        return agent,{'fake':True},0.1
    monkeypatch.setattr(bench,'run_worker',fake_worker)
    row=bench.attempt(case,tmp_path/'attempt',300,100)
    assert row['artifact_passed'] and row['workflow_done'] and row['discovery']['end_to_end_passed']
    assert bench.summary([row])['discovery_summary']['end_to_end']['numerator']==1
