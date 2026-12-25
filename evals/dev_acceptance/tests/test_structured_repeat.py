from collections import Counter
from pathlib import Path
import json
from types import SimpleNamespace

import pytest
from evals.dev_acceptance import structured_repeat as repeat


def make_row(s,index,passed=True,valid=True,*,outcome=None):
    return {'id':s.id,'kind':s.kind,'mode':s.mode,'repeat_index':index,'attempt_id':f'r{index:02}_{s.id}',
            'agent':{'outcome':outcome or ('done' if passed else 'blocked')},'grade':{'passed':passed},
            'artifact_passed':passed,'workflow_done':passed,'eligible_for_capability_metrics':valid,
            'measurement_error':not valid,'route':{'matches':passed,'source':'model'}}


def test_selection_and_round_order_are_prespecified():
    selected=repeat.select();p=repeat.sample_plan(selected)
    assert len(selected)==20 and p['scheduled_attempts']==60
    assert Counter(s.kind for s in selected)=={'fix':7,'feature':7,'test_generation':6}
    assert Counter(s.mode for s in selected)=={'implementation':7,'compound':7,'test_generation':6}
    assert set(repeat.MANDATORY)<={s.id for s in selected}
    assert p==repeat.sample_plan(repeat.select())
    orders=[[r['id'] for r in p['schedule'] if r['repeat_index']==i] for i in (1,2,3)]
    assert all(len(set(x))==20 for x in orders) and len({tuple(x) for x in orders})==3
    assert len({r['directory'] for r in p['schedule']})==60


def test_stability_denominators_and_unknown_are_not_failures():
    a,b,c,d,e=repeat.select()[:5]
    rows=[make_row(a,i) for i in (1,2,3)]+[make_row(b,i,i!=2) for i in (1,2,3)]
    rows += [make_row(c,i,False) for i in (1,2,3)]+[make_row(d,i,valid=i!=2) for i in (1,2,3)]
    rows += [make_row(e,1)]
    result=repeat.stability_summary(rows,[a,b,c,d,e],3);s=result['joint_stability']
    assert (s['stable_success'],s['mixed'],s['stable_failure'],s['unknown'])==(1,1,1,2)
    assert s['stable_success_rate']==repeat.ratio(1,3) and s['stable_success_over_all_selected']==repeat.ratio(1,5)
    assert result['ineligible_attempts']==1 and result['not_run_attempts']==2
    assert result['joint_success_rate']==repeat.ratio(8,12)
    with pytest.raises(ValueError,match='duplicate'):repeat.stability_summary(rows+[rows[0]],[a,b,c,d,e],3)


def test_controller_stops_and_resumes_remaining_slots_without_reexecution(tmp_path,monkeypatch):
    selected=repeat.select()[:2];monkeypatch.setattr(repeat,'select',lambda:selected)
    monkeypatch.setattr(repeat,'validate_controls',lambda *_:None)
    monkeypatch.setattr(repeat,'identity',lambda:{'frozen':'suite'})
    monkeypatch.setattr(repeat,'fingerprint',lambda *_:{'sha256':'fixed'})
    monkeypatch.setattr(repeat,'run_manifest',lambda *a,**k:{'source':{'sha256':'fixed'},'configuration':k['configuration'],
                         'dataset_sha256':'fixed','model':'fake','provider_kind':'fake','flags':{},'environment':{}})
    calls=[]
    def fake_attempt(s,folder,*args):
        folder.mkdir(parents=True);calls.append(folder)
        return make_row(s,1,passed=len(calls)!=1,valid=len(calls)!=1,outcome='environment_blocked' if len(calls)==1 else 'done')
    monkeypatch.setattr(repeat,'attempt',fake_attempt)
    controls=tmp_path/'controls.json';controls.write_text('{}',encoding='utf8');out=tmp_path/'run'
    first=repeat.run(out,controls,300,80,2)
    assert not first['complete'] and first['stability']['completed_attempts']==1 and len(calls)==1
    second=repeat.run(out,controls,300,80,2,resume=True)
    assert second['complete'] and len(calls)==4 and len(set(calls))==4
    assert second['stability']['joint_stability']['unknown']==1
    with pytest.raises(ValueError,match='identical frozen'):repeat.run(out,controls,300,81,2,resume=True)


def test_interrupted_attempt_is_unknown(tmp_path):
    s=repeat.select()[0];folder=tmp_path/'partial';folder.mkdir()
    r=repeat.interrupted_row(s,folder)
    assert not repeat.eligible(r) and r['agent']['outcome']=='interrupted'
