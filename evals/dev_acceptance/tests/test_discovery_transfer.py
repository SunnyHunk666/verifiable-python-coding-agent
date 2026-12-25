"""Transfer-suite invariants and independent scorer controls (no model)."""
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from evals.dev_acceptance import discovery_transfer as transfer
from evals.dev_acceptance import discovery_benchmark as base
from evals.dev_acceptance.discovery_cases import DISCOVERY_CASES
from evals.dev_acceptance.discovery_transfer_cases import HOLDOUT_CASES
from evals.dev_acceptance.discovery_specialized_eval import score, synthetic_evidence
from evals.dev_acceptance.discovery_latency import analyze, requests, summarize
from evals.experiment_metrics import fingerprint


def test_holdout_boundary_and_balance(tmp_path):
    assert len(HOLDOUT_CASES)==20
    assert len({c.id for c in HOLDOUT_CASES})==20
    assert not {c.id for c in HOLDOUT_CASES}&{c.id for c in DISCOVERY_CASES}
    assert Counter(c.category for c in HOLDOUT_CASES)==dict.fromkeys(('pathless_fix','pathless_feature','distractor','test_destination','compound'),4)
    assert not {c.request for c in HOLDOUT_CASES}&{c.request for c in DISCOVERY_CASES}
    for case in HOLDOUT_CASES:
        public=case.public_files();request=base.public_request(case,tmp_path,100)
        assert set(request)=={'router','discovery_specialized','goal','public_specification','workspace','max_steps_per_flow'}
        assert 'hidden_acceptance.py' not in public and 'tests/test_existing.py' in public
        assert case.reference!=case.alternative and all(name not in public for name,_ in case.reference if name.startswith('tests/'))
        for stage in case.stages:
            assert all(p not in request['goal'] for p in stage.paths)
            if stage.named_subject:assert stage.subject in request['goal']
        for name,source in (*case.files,*case.reference,*case.alternative,('hidden.py',case.hidden),*(p for patch in case.mutants+case.equivalents for p in patch)):
            if name.endswith('.py'):compile(source,name,'exec')


@pytest.mark.parametrize('case',HOLDOUT_CASES,ids=lambda c:c.id)
def test_transfer_synthetic_paths(case):
    for solution in (case.reference,case.alternative):
        r=score(case,*synthetic_evidence(case,solution))
        assert r['route_match'] and r['registration_passed'] and r['delivery_passed'] and r['end_to_end_passed']
    route,agent,trace,judged=synthetic_evidence(case,case.reference)
    trace[0]['tool_calls']=[c for c in trace[0]['tool_calls'] if c['name'] not in ('read','ls')]
    assert score(case,route,agent,trace,judged)['registration_passed'] is False


def test_runtime_identity_excludes_only_evaluation_files():
    fake={'files':{'config.yaml':'config','agent/goal.py':'runtime','evals/a.py':'eval'}}
    assert transfer.runtime_identity(fake)==transfer.runtime_identity({'files':{**fake['files'],'evals/a.py':'other'}})
    assert transfer.runtime_identity(fake)!=transfer.runtime_identity({'files':{**fake['files'],'agent/goal.py':'modified'}})


def test_schedule_and_own_calibration(tmp_path):
    slots=transfer.schedule(HOLDOUT_CASES,3)
    assert len(slots)==60 and len({s['directory'] for s in slots})==60
    assert slots==transfer.schedule(HOLDOUT_CASES,3)
    control=tmp_path/'control.json';control.write_text(json.dumps({'identity':base.identity(),'complete':True,'passed':True,'rows':[{'id':c.id,'passed':True} for c in DISCOVERY_CASES]}))
    with pytest.raises(ValueError):transfer.validate_controls(control)
    report={'identity':transfer.identity(),'complete':True,'passed':True,'rows':[{'id':c.id,'passed':True} for c in HOLDOUT_CASES]}
    control.write_text(json.dumps(report));transfer.validate_controls(control)
    report['rows'].pop();control.write_text(json.dumps(report))
    with pytest.raises(ValueError):transfer.validate_controls(control)


def test_latency_reports_censored_request_and_plan_stage(tmp_path):
    path=tmp_path/'requests.jsonl'
    events=[{'event':'request_start','request_id':1,'phase':'routing','step':None},
            {'event':'request_end','request_id':1,'outcome':'success','elapsed_seconds':4},
            {'event':'request_start','request_id':2,'phase':'execution','step':2,'timeout_seconds':270},
            {'event':'request_end','request_id':2,'outcome':'error','error_type':'APITimeoutError','elapsed_seconds':270},
            {'event':'request_start','request_id':3,'phase':'execution','step':1,'timeout_seconds':250}]
    path.write_text('\n'.join(json.dumps(e) for e in events),encoding='utf8');rows,issues=requests(path,[{'workflow':'discovery'},{'workflow':'feature'},{'workflow':'discovery'}])
    assert not issues and rows[1]['workflow']=='discovery' and rows[2]['workflow']=='feature'
    assert rows[2]['status']=='unfinished' and rows[2]['elapsed_seconds'] is None
    r=summarize(rows,120);assert r['started']==3 and r['ended']==2 and r['unfinished']==1 and r['long_completed']==1 and r['latency']['observed']==2


def test_rescored_report_verified_against_original(tmp_path):
    raw=tmp_path/'raw';raw.mkdir();original=raw/'results.json';slot='round_01/example';d=raw/slot;d.mkdir(parents=True)
    row={'id':'example','repeat_index':1,'directory':slot,'agent':{'outcome':'timeout'}}
    original.write_text(json.dumps({'complete':True,'rows':[row]}),encoding='utf8')
    (d/'requests.jsonl').write_text(json.dumps({'event':'request_start','request_id':1,'phase':'execution','step':0}),encoding='utf8')
    report=tmp_path/'rescore.json';report.write_text(json.dumps({'complete':True,'rows':[row],'source_report':str(original),'source_report_sha256':sha256(original.read_bytes()).hexdigest()}),encoding='utf8')
    assert analyze(report)['overall']['unfinished']==1
    original.write_text('{}',encoding='utf8')
    with pytest.raises(ValueError):analyze(report)
