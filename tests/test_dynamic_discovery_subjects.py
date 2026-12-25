"""Deferred test subjects: actual P0 failures replayed through real tools and pytest."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from agent.contracts import PlanProgress, CONTRACT_VERSION
from agent.create_agent import _build_agent, _current_requirements
from agent.planning.discovery_binding import effective_test_subjects, defines_symbol
from agent.goal_resolver import Goal
from agent.verification.structured_pairs import pair_tasks, snapshot_bytes
from agent.verification.test_quality import quality_tasks
from evals.dev_acceptance.discovery_cases import DISCOVERY_CASES
from evals.dev_acceptance.discovery_specialized_grader import setup
from evals.dev_acceptance.discovery_specialized_eval import route_check
from intent.taxonomy import IntentTask, related_test_steps, TaskPlan
from tools.executor import ToolCall
from web.server import WebSession, _decision_payload, resolve_structured_turn


FIXTURES=json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/discovery_p0_subject_regressions.json').read_text(encoding='utf-8'))


def find(id):return next(c for c in DISCOVERY_CASES if c.id==id)


def runtime(root,goal,monkeypatch):
    monkeypatch.setenv('OPENCLAW_SANDBOX_ROOT',str(root));monkeypatch.setenv('OPENCLAW_AUTO_COMMIT','0')
    monkeypatch.setenv('PATH',str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])
    rt=_build_agent(root,root);rt.goal.reset(goal.spec.objective,goal.spec)
    seq=iter(range(200))
    def call(name,**args):return rt.executor.execute(ToolCall(str(next(seq)),name,args))
    return rt,call


def resolve_fixture(root,fixture):
    client=Mock();client.chat.return_value={'content':fixture['raw_model_output']}
    _,goal=resolve_structured_turn(fixture['request'],root,WebSession(),client_factory=lambda:client)
    assert isinstance(goal,Goal),goal
    return goal


def read(call,path):assert not call('read',path=path).is_error


@pytest.mark.parametrize('fixture',FIXTURES,ids=lambda f:f['id'])
def test_real_archived_subject_failures_now_require_and_bind_defining_source(tmp_path,monkeypatch,fixture):
    case=find(fixture['id']);root=tmp_path/'workspace';setup(case,root)
    goal=resolve_fixture(root,fixture);rt,call=runtime(root,goal,monkeypatch)
    assert route_check(case,_decision_payload(goal)['spec'])['matches']
    task_step=fixture['failed_stage']+1;source=fixture['required_reads'][0]
    subject=goal.spec.plan.tasks[task_step].test_subjects[0]
    assert not subject.file and subject.symbol
    if case.kind=='compound':
        assert subject.related_steps==(1,) and pair_tasks(goal.spec.plan)=={task_step:(1,)}
        baseline=(root/source).read_bytes();read(call,source)
        assert call('complete_task',step_id=0,write_paths=[source],evidence='actual source').metadata.get('step_receipt')
        assert not call('write',path=source,content=dict(case.reference)[source]).is_error
        assert snapshot_bytes(rt.goal.progress.implementation_baselines['1'][source])==baseline
        submitted=call('complete_task',step_id=1,artifacts=[source]);assert submitted.metadata.get('step_receipt'),submitted.content
        assert source in submitted.content and source in _current_requirements(rt.goal)
    else:
        assert subject.related_steps==() and goal.spec.plan.tasks[0].workflow=='analysis'
        read(call,'app.py');read(call,source)
        assert call('complete_task',step_id=0).metadata.get('step_receipt')
    discovery_step=fixture['failed_stage'];assert rt.goal.progress.index==discovery_step
    # These exact read paths and destination were accepted by the old runtime.
    for path in fixture['observed_reads']:read(call,path)
    rejected=call('complete_task',step_id=discovery_step,write_paths=fixture['destination'],evidence='archived selection')
    assert rejected.metadata['step_rejection']['code']=='discovery_subject_unbound',rejected.content
    assert rt.goal.progress.index==discovery_step
    read(call,source)
    registered=call('complete_task',step_id=discovery_step,write_paths=fixture['destination'],evidence='Read actual definition')
    assert registered.metadata.get('step_receipt'),registered.content
    receipt=registered.metadata['step_receipt'];assert receipt['bound_test_subjects'][0]['file']==source
    assert receipt['subject_digests'][source]==sha256((root/source).read_bytes()).hexdigest()
    assert effective_test_subjects(rt.goal.progress,task_step)[0].file==source
    assert source in _current_requirements(rt.goal)
    state=deepcopy(rt.goal.progress.to_dict());restored=PlanProgress.from_dict(goal.spec.plan,state)
    assert restored.to_dict()==state
    forged=deepcopy(state);forged['receipts'][str(discovery_step)]['bound_test_subjects'][0]['file']='utils/formatting.py'
    with pytest.raises(ValueError):PlanProgress.from_dict(goal.spec.plan,forged)
    assert call('write',path=source,content='bad').is_error
    selected=fixture['destination'][0]
    generated=next(content for path,content in case.reference if path.startswith('tests/'))
    assert not call('write',path=selected,content=generated).is_error
    accepted=call('complete_task',step_id=task_step,artifacts=[selected]);assert accepted.metadata.get('step_receipt'),accepted.content
    result=call('run_tests');assert result.metadata.get('test_ok'),result.content
    if case.kind=='compound':
        rows=result.metadata.get('structured_pairs') or accepted.metadata.get('structured_pairs') or []
        assert rows and rows[0]['verdict']=='distinguishes_change',result.content
        assert rows[0]['reverted_files']==[source]
    else:
        assert quality_tasks(goal.spec,rt.goal.progress)[task_step][0].file==source
        quality=result.metadata.get('test_quality') or accepted.metadata.get('test_quality') or []
        assert quality and quality[0]['subjects'][0]['file']==source
    call('goal_complete');assert rt.goal.outcome=='done',rt.goal.block_reason


def standalone(root):
    from agent.planning.interpretation_router import resolve_interpretation
    from intent.interpretation import Claim,Operand,Action,Reading,Interpretation
    text='给当前 foo 函数写单元测试。'
    reading=Reading(Claim('request',text),actions=(Action(Claim('write_tests','写单元测试'),test_subjects=(Operand('foo','foo'),)),))
    goal=resolve_interpretation(text,Interpretation('model',reading),root)
    assert isinstance(goal,Goal)
    return goal


def test_ambiguous_same_symbol_is_not_silently_bound_and_cannot_grant_source_write(tmp_path,monkeypatch):
    (tmp_path/'a.py').write_text('def foo(): return 1\n',encoding='utf-8')
    (tmp_path/'b.py').write_text('def foo(): return 2\n',encoding='utf-8')
    (tmp_path/'app.py').write_text('from a import foo\n',encoding='utf-8')
    (tmp_path/'tests').mkdir();goal=standalone(tmp_path);rt,call=runtime(tmp_path,goal,monkeypatch)
    for path in ('a.py','b.py','app.py'):read(call,path)
    def register(**extra):return call('complete_task',step_id=0,write_paths=['tests/test_new.py'],evidence='select implementation',**extra)
    assert 'Ambiguous test subject' in register().content
    assert not register(subject_paths=['app.py']).metadata.get('step_receipt')
    assert not register(subject_paths=['../a.py']).metadata.get('step_receipt')
    assert not register(subject_paths=['a.py','b.py']).metadata.get('step_receipt')
    r=register(subject_paths=['a.py']);assert r.metadata['step_receipt']['bound_test_subjects'][0]['file']=='a.py'
    assert call('write',path='a.py',content='bad').is_error
    (tmp_path/'a.py').write_text('def foo(): return 3\n',encoding='utf-8')
    assert call('write',path='tests/test_new.py',content='def test_x(): assert True').is_error
    assert call('complete_task',step_id=1,artifacts=['tests/test_new.py']).metadata['step_rejection']['code']=='test_subject_binding_stale'


def test_symbol_association_is_unique_and_exact():
    known=IntentTask('fix','modify',target_symbol='foo',workflow='bugfix')
    other=IntentTask('write','modify',target_symbol='bar',workflow='feature')
    assert related_test_steps([known,other],'','foo')==(0,)
    assert related_test_steps([known,known],'','foo')==()
    assert related_test_steps([known],'','food')==()
    assert related_test_steps([known],'unrelated.py','foo')==()
    assert defines_symbol(b'def foo(): return 1\n','a.py','foo')
    assert not defines_symbol(b'from a import foo\n','app.py','foo')
    assert not defines_symbol(b'def food(): return 1\n','a.py','foo')
    assert defines_symbol(b'class Foo:\n    def bar(self): return 1\n','pkg/a.py','Foo.bar')


def test_read_digest_must_be_current_and_not_restored_from_unfinished_discovery(tmp_path,monkeypatch):
    (tmp_path/'a.py').write_text('def foo(): return 1\n',encoding='utf-8')
    (tmp_path/'tests').mkdir();goal=standalone(tmp_path);rt,call=runtime(tmp_path,goal,monkeypatch)
    read(call,'a.py');assert 'a.py' in rt.goal.progress.discovery_read_digests
    saved=rt.goal.progress.to_dict();restored=PlanProgress.from_dict(goal.spec.plan,saved)
    assert not restored.discovery_reads and not restored.discovery_read_digests
    (tmp_path/'a.py').write_text('def foo(): return 2\n',encoding='utf-8')
    def register():return call('complete_task',step_id=0,write_paths=['tests/test_new.py'],evidence='definition read')
    assert register().metadata['step_rejection']['code']=='discovery_subject_unbound'
    read(call,'a.py');assert register().metadata['step_receipt']['bound_test_subjects'][0]['file']=='a.py'


def test_contract_version_changed_for_new_receipts():
    assert CONTRACT_VERSION>=8
