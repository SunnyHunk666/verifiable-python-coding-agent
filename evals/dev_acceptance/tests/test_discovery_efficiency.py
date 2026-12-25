from copy import deepcopy
from pathlib import Path
import json
from types import SimpleNamespace

import pytest

from evals.dev_acceptance import discovery_benchmark as bench
from evals.dev_acceptance.discovery_cases import DISCOVERY_CASES
from evals.dev_acceptance.discovery_specialized_eval import score, synthetic_evidence
from evals.dev_acceptance.discovery_efficiency import stage_efficiency, efficiency_summary, stability, load_events
from evals.dev_acceptance.discovery_telemetry import StageRecorder


def find(id):return next(c for c in DISCOVERY_CASES if c.id==id)


def ev(ts,event,**kwargs):return {'monotonic_seconds':ts,'event':event,**kwargs}


def tool(ts,name,before,after,arguments=None,**kwargs):
    return ev(ts,'tool_end',name=name,step_before=before,step_after=after,arguments=arguments or {},is_error=kwargs.pop('is_error',False),**kwargs)


def test_discovery_metrics_separate_auxiliary_reads_from_known_decoys():
    c=find('discovery-decoy-active-discount');route,agent,trace,grade=synthetic_evidence(c,c.reference);d=score(c,route,agent,trace,grade)
    events=[ev(100,'execution_start',step=0),tool(102,'read',0,0,{'path':'app.py'}),tool(104,'read',0,0,{'path':'legacy/discount.py'}),
            tool(105,'read',0,0,{'path':'checkout/discount.py'}),tool(106,'read',0,0,{'path':'checkout/discount.py'}),
            tool(107,'read',0,0,{'path':'missing.py'},is_error=True),
            tool(110,'complete_task',0,0,{'step_id':0,'write_paths':['legacy/discount.py']}),
            tool(114,'complete_task',0,1,{'step_id':0,'write_paths':['checkout/discount.py']},receipt_step=0,receipt_workflow='discovery'),
            tool(150,'read',1,1,{'path':'checkout/discount.py'}),ev(180,'execution_end',step=1)]
    r=stage_efficiency(c,route,d,events);s=r['steps'][0]
    assert s['registration_wall_seconds']==14 and s['valid_registration_wall_seconds']==14
    assert s['successful_read_calls']==4 and s['distinct_read_paths']==3 and s['required_read_calls']==2
    assert s['known_distractor_read_calls']==1 and s['auxiliary_read_calls']==2 and s['failed_read_calls']==1
    assert s['registration_attempts_in_stage']==2 and s['rejected_registration_attempts_in_stage']==1 and s['invalid_target_proposals_in_stage']==1
    assert s['first_proposal_target_correct'] is False and s['first_submission_accepted'] is False
    report=efficiency_summary([{'efficiency':r}]);assert report['registration_attempts']['mean']==2
    assert report['registration_wall_seconds']['p50']==14


def test_compound_wall_time_excludes_intervening_mutation_and_counts_wrong_step_proposal():
    c=find('discovery-compound-two-targets');route,agent,trace,grade=synthetic_evidence(c,c.reference);d=score(c,route,agent,trace,grade)
    events=[ev(0,'execution_start',step=0),tool(1,'read',0,0,{'path':'orders/price.py'}),
            tool(5,'complete_task',0,1,{'step_id':0,'write_paths':['orders/price.py']},receipt_step=0,receipt_workflow='discovery'),
            tool(40,'complete_task',1,2,receipt_step=1,receipt_workflow='bugfix'),
            tool(41,'complete_task',2,2,{'step_id':0,'write_paths':['orders/labels.py']}),
            tool(43,'read',2,2,{'path':'orders/labels.py'}),tool(45,'complete_task',2,3,{'step_id':2,'write_paths':['orders/labels.py']},receipt_step=2,receipt_workflow='discovery'),ev(60,'execution_end',step=3)]
    r=stage_efficiency(c,route,d,events);a,b=r['steps'];assert a['registration_wall_seconds']==b['registration_wall_seconds']==5
    assert b['first_proposal_target_correct'] and not b['first_submission_accepted'] and b['wrong_step_id_proposals']==1


def test_missing_or_incomplete_evidence_is_not_zero_seconds():
    c=find('discovery-fix-shipping');route,agent,trace,grade=synthetic_evidence(c,c.reference);d=score(c,route,agent,trace,grade)
    assert stage_efficiency(c,route,d,None)['status']=='telemetry_unavailable'
    evs=[ev(7,'execution_start',step=0),tool(10,'read',0,0,{'path':'shipping/rates.py'})]
    r=stage_efficiency(c,route,d,evs)['steps'][0]
    assert r['reached'] and not r['timing_complete'] and r['registration_wall_seconds'] is None and r['observed_elapsed_seconds']==3
    assert stage_efficiency(c,route,{'route_match':False},evs)['status']=='route_not_valid'


def test_reopened_stage_counts_visits_and_only_total_when_closed():
    c=find('discovery-fix-shipping');route,agent,trace,grade=synthetic_evidence(c,c.reference);d=score(c,route,agent,trace,grade)
    events=[ev(1,'execution_start',step=0),tool(3,'complete_task',0,1,{'step_id':0,'write_paths':['shipping/rates.py']},receipt_step=0,receipt_workflow='discovery'),
            tool(10,'goal_complete',1,0),tool(14,'complete_task',0,1,{'step_id':0,'write_paths':['shipping/rates.py']},receipt_step=0,receipt_workflow='discovery'),ev(20,'execution_end',step=1)]
    s=stage_efficiency(c,route,d,events)['steps'][0];assert s['visit_count']==2 and s['registration_wall_seconds']==6
    s=stage_efficiency(c,route,d,events[:3])['steps'][0];assert s['registration_wall_seconds'] is None


def test_automatic_final_verification_does_not_invalidate_closed_discovery_interval():
    c=find('discovery-fix-shipping');route,agent,trace,grade=synthetic_evidence(c,c.reference);d=score(c,route,agent,trace,grade)
    events=[ev(0,'execution_start',step=0),tool(5,'complete_task',0,1,{'step_id':0,'write_paths':['shipping/rates.py']},receipt_step=0,receipt_workflow='discovery'),
            tool(20,'complete_task',1,2,receipt_step=1,receipt_workflow='bugfix'),ev(22,'execution_end',step=3)]
    r=stage_efficiency(c,route,d,events)
    assert r['status']=='observed' and r['non_discovery_transitions']==1 and r['steps'][0]['registration_wall_seconds']==5


def test_gap_entering_discovery_invalidates_only_that_stage_timing():
    c=find('discovery-compound-two-targets');route,agent,trace,grade=synthetic_evidence(c,c.reference);d=score(c,route,agent,trace,grade)
    events=[ev(0,'execution_start',step=0),tool(5,'complete_task',0,1,{'step_id':0,'write_paths':['orders/price.py']},receipt_step=0,receipt_workflow='discovery'),
            tool(40,'read',2,2,{'path':'orders/labels.py'},started_monotonic_seconds=39),
            tool(45,'complete_task',2,3,{'step_id':2,'write_paths':['orders/labels.py']},receipt_step=2,receipt_workflow='discovery'),ev(60,'execution_end',step=3)]
    r=stage_efficiency(c,route,d,events)
    assert r['status']=='incomplete_timeline' and r['steps'][0]['registration_wall_seconds']==5
    assert r['steps'][1]['registration_wall_seconds'] is None and r['steps'][1]['observed_elapsed_seconds']==6


def test_telemetry_recorder_serializes_only_safe_arguments(tmp_path):
    r=StageRecorder(tmp_path/'events.jsonl');r.emit('execution_start',step=0)
    call=SimpleNamespace(name='complete_task',arguments={'step_id':0,'write_paths':['a.py'],'evidence':'not retained'})
    result=SimpleNamespace(is_error=False,metadata={'step_receipt':{'step_id':0,'workflow':'discovery','evidence':'not retained'}})
    r.tool(call,result,0,1,0);r.emit('execution_end',step=1)
    rows=load_events(r.path);assert len(rows)==3 and rows[1]['arguments']=={'step_id':0,'write_paths':['a.py']}
    assert 'not retained' not in r.path.read_text(encoding='utf8')


def make_row(c,n,pass_=True,ineligible=False):
    return {'id':c.id,'category':c.category,'repeat_index':n,'agent':{'outcome':'environment_blocked' if ineligible else 'done'},
            'grade':{'passed':pass_},'eligible_for_capability_metrics':not ineligible,'artifact_passed':pass_,'workflow_done':pass_,
            'discovery':{'route_match':pass_,'end_to_end_passed':pass_,'applicable':True,'steps':[],'route_errors':[],
                         'registration_passed':pass_,'delivery_passed':pass_,'status':'passed' if pass_ else 'failed'},'efficiency':{'status':'unavailable','steps':[]}}


def test_stability_keeps_unknown_separate():
    a,b,c=DISCOVERY_CASES[:3];rows=[make_row(a,n) for n in (1,2,3)]+[make_row(b,n,n!=2) for n in (1,2,3)]+[make_row(c,1),make_row(c,2,ineligible=True)]
    r=stability(rows,[a,b,c],3)['discovery'];assert (r['stable_success'],r['mixed'],r['unknown'])==(1,1,1)


def test_resume_frozen_schedule_preserves_ineligible_slot(tmp_path,monkeypatch):
    cases=DISCOVERY_CASES[:2];controls=tmp_path/'controls.json';controls.write_text('{}',encoding='utf8');out=tmp_path/'run';out.mkdir()
    monkeypatch.setattr(bench,'validate_controls',lambda *_:None);monkeypatch.setattr(bench,'identity',lambda:{'frozen':'suite'})
    monkeypatch.setattr(bench,'fingerprint',lambda *_:{'sha256':'fixed'})
    monkeypatch.setattr(bench,'run_manifest',lambda *a,**k:{'source':{'sha256':'fixed'},'configuration':k['configuration'],'model':'fake','provider_kind':'fake','dataset_sha256':'fake','environment':{},'flags':{}})
    calls=[]
    def fake(case,folder,*args):
        folder.mkdir(parents=True);calls.append(folder);return make_row(case,0,ineligible=len(calls)==1)
    monkeypatch.setattr(bench,'attempt',fake)
    assert not bench.run(out,cases,3,300,100,controls)
    assert len(calls)==1
    assert bench.run(out,cases,3,300,100,controls,resume=True)
    report=json.loads((out/'results.json').read_text(encoding='utf8'));assert report['complete'] and len(calls)==6==len(set(calls))
    assert report['stability']['discovery']['unknown']==1
    with pytest.raises(ValueError,match='identical frozen'):bench.run(out,cases,3,301,100,controls,resume=True)
