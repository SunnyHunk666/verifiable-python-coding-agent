"""Staged write grants: real over-registration replays and multi-file controls."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from agent.contracts import PlanProgress, scope_for
from agent.create_agent import _build_agent, _current_requirements
from agent.goal_resolver import Goal, GoalSpec
from evals.dev_acceptance.discovery_cases import DISCOVERY_CASES
from evals.dev_acceptance.discovery_specialized_grader import setup, grade
from intent.taxonomy import IntentTask, TaskPlan
from tools.executor import ToolCall
from web.server import WebSession, resolve_structured_turn

FIXTURES=json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/discovery_stage_scope_regressions.json').read_text(encoding='utf8'))


def runtime(root,spec,monkeypatch):
    root=root.resolve();monkeypatch.setenv('OPENCLAW_SANDBOX_ROOT',str(root));monkeypatch.setenv('OPENCLAW_AUTO_COMMIT','0')
    monkeypatch.setenv('PATH',str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])
    rt=_build_agent(root,root);rt.goal.reset(spec.objective,spec);seq=iter(range(200))
    def call(name,**args):return rt.executor.execute(ToolCall(str(next(seq)),name,args))
    return rt,call


def read(call,*paths):
    for path in paths:assert not call('read',path=path).is_error,path


def register(call,step,paths):return call('complete_task',step_id=step,write_paths=paths,evidence='Observed current scope')


@pytest.mark.parametrize('fixture',FIXTURES,ids=lambda f:f"round-{f['repeat_index']}")
def test_archived_overregistration_rejected_and_true_steps_finish(tmp_path,monkeypatch,fixture):
    case=next(c for c in DISCOVERY_CASES if c.id==fixture['id']);root=tmp_path/'workspace';setup(case,root)
    client=Mock();client.chat.return_value={'content':fixture['raw_model_output']}
    _,goal=resolve_structured_turn(fixture['request'],root,WebSession(),client_factory=lambda:client)
    assert isinstance(goal,Goal);rt,call=runtime(root,goal.spec,monkeypatch)
    assert 'payable' in _current_requirements(rt.goal) and 'order_label' in _current_requirements(rt.goal)
    read(call,*fixture['observed_reads'])
    rejection=register(call,0,fixture['bad_paths'])
    assert rejection.metadata['step_rejection']['code']=='discovery_stage_scope_conflict'
    assert 'orders/labels.py' in rejection.content and 'step(s) [3]' in rejection.content
    assert rt.goal.progress.index==0 and call('write',path='orders/price.py',content='bad').is_error
    accepted=register(call,0,['orders/price.py']);receipt=accepted.metadata['step_receipt'];proof=receipt['stage_scope']
    assert proof['mode']=='anchored' and proof['primary_paths']=={'orders/price.py':['payable']}
    assert proof['other_owned_paths']=={'orders/labels.py':[3]}
    assert scope_for(goal.spec,rt.goal.progress.current,rt.goal.progress).write==('orders/price.py',)
    assert call('write',path='orders/labels.py',content='bad').is_error
    state=deepcopy(rt.goal.progress.to_dict());restored=PlanProgress.from_dict(goal.spec.plan,state)
    assert restored.to_dict()==state
    forged=deepcopy(state);forged['receipts']['0']['write_paths'].append('orders/labels.py')
    with pytest.raises(ValueError):PlanProgress.from_dict(goal.spec.plan,forged)
    forged=deepcopy(state);forged['receipts']['0'].pop('stage_scope')
    with pytest.raises(ValueError):PlanProgress.from_dict(goal.spec.plan,forged)
    # A raw list must not grant writes even in a corrupted in-memory state.
    rt.goal.progress.receipts['0'].pop('stage_scope')
    assert call('write',path='orders/price.py',content='bad').is_error
    rt.goal.progress=restored
    assert not call('write',path='orders/price.py',content=dict(case.reference)['orders/price.py']).is_error
    assert call('complete_task',step_id=1,artifacts=['orders/price.py']).metadata.get('step_receipt')
    assert rt.goal.progress.index==2
    read(call,'orders/price.py','orders/labels.py')
    assert not register(call,2,['orders/price.py','orders/labels.py']).metadata.get('step_receipt')
    assert register(call,2,['orders/labels.py']).metadata['step_receipt']['stage_scope']['primary_paths']=={'orders/labels.py':['order_label']}
    assert call('write',path='orders/price.py',content='bad').is_error
    assert not call('write',path='orders/labels.py',content=dict(case.reference)['orders/labels.py']).is_error
    assert call('complete_task',step_id=3,artifacts=['orders/labels.py']).metadata.get('step_receipt')
    assert call('run_tests').metadata.get('test_ok');call('goal_complete');assert rt.goal.outcome=='done'
    assert grade(case,root,tmp_path/'grader')['passed']


def staged_spec(root,*,first='compute',flow='bugfix',other='render'):
    tasks=(IntentTask('explain','read',workflow='discovery'),
           IntentTask('fix' if flow=='bugfix' else 'write','modify',target_symbol=first,depends_on=(0,),workflow=flow),
           IntentTask('explain','read',depends_on=(1,),workflow='discovery'),
           IntentTask('write','modify',target_symbol=other,depends_on=(2,),workflow='feature'),
           IntentTask('test','run',depends_on=(3,),workflow='verification'))
    return GoalSpec('先修复计算，再扩展标签。','fix',root.resolve(),operation='modify',source='web_structured',acceptance='tests',
                    plan=TaskPlan(tasks),write_scope=(),read_scope=('.',))


def files(root,rows):
    for name,source in rows.items():
        path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(source,encoding='utf8')


def test_genuine_multifile_dependencies_are_allowed_but_common_caller_not_enough(tmp_path,monkeypatch):
    files(tmp_path,{'pkg/primary.py':'from .middle import adjust\ndef compute(): return adjust(1)\n',
                    'pkg/middle.py':'from .helper import unit\ndef adjust(x): return unit(x)\n',
                    'pkg/helper.py':'def unit(x): return x+1\n',
                    'pkg/other.py':'def extra(): return 2\n',
                    'pkg/labels.py':'def render(): return "old"\n',
                    'app.py':'from pkg.primary import compute\nfrom pkg.other import extra\n',
                    'tests/test_existing.py':'def test_old(): assert True\n'})
    spec=staged_spec(tmp_path);rt,call=runtime(tmp_path,spec,monkeypatch)
    read(call,'pkg/primary.py','pkg/middle.py','pkg/helper.py','pkg/other.py','pkg/labels.py','app.py')
    # The unrelated module shares an entrypoint, not a dependency chain.
    assert 'not a current target' in register(call,0,['pkg/primary.py','pkg/other.py']).content
    assert 'Stage scope conflict' in register(call,0,['pkg/primary.py','pkg/labels.py']).content
    assert 'Missing or ambiguous current target' in register(call,0,['pkg/other.py']).content
    accepted=register(call,0,['pkg/primary.py','pkg/helper.py'])
    proof=accepted.metadata['step_receipt']['stage_scope']
    assert proof['support_chains']=={'pkg/helper.py':['pkg/primary.py','pkg/middle.py','pkg/helper.py']}
    assert set(scope_for(spec,rt.goal.progress.current,rt.goal.progress).write)=={'pkg/primary.py','pkg/helper.py'}
    assert not call('write',path='pkg/helper.py',content='def unit(x): return x\n').is_error
    assert not call('write',path='pkg/primary.py',content='from .middle import adjust\ndef compute(): return adjust(2)\n').is_error
    assert call('write',path='pkg/middle.py',content='bad').is_error  # read-only intermediary is not auto-granted
    assert call('write',path='pkg/other.py',content='bad').is_error
    assert call('complete_task',step_id=1,artifacts=['pkg/primary.py','pkg/helper.py']).metadata.get('step_receipt')


def test_helper_only_repair_preserves_readonly_primary(tmp_path,monkeypatch):
    files(tmp_path,{'primary.py':'from helper import adjust\ndef compute(): return adjust(1)\n',
                    'helper.py':'def adjust(x): return x+1\n','labels.py':'def render(): return "old"\n',
                    'test_old.py':'def test_old(): assert True\n'})
    spec=staged_spec(tmp_path);rt,call=runtime(tmp_path,spec,monkeypatch);read(call,'primary.py','helper.py','labels.py')
    proof=register(call,0,['helper.py']).metadata['step_receipt']['stage_scope']
    assert proof['primary_paths']=={} and proof['read_only_anchors']=={'primary.py':['compute']}
    assert proof['support_chains']=={'helper.py':['primary.py','helper.py']}
    assert scope_for(spec,rt.goal.progress.current,rt.goal.progress).write==('helper.py',)
    assert call('write',path='primary.py',content='bad').is_error
    assert not call('write',path='helper.py',content='def adjust(x): return x\n').is_error


def test_same_file_can_contain_both_stage_symbols(tmp_path,monkeypatch):
    files(tmp_path,{'both.py':'def compute(): return 1\ndef render(): return "old"\n','test_old.py':'def test_old(): assert True\n'})
    spec=staged_spec(tmp_path);rt,call=runtime(tmp_path,spec,monkeypatch);read(call,'both.py')
    assert register(call,0,['both.py']).metadata['step_receipt']['stage_scope']['primary_paths']=={'both.py':['compute']}
    assert not call('write',path='both.py',content='def compute(): return 2\ndef render(): return "old"\n').is_error
    assert call('complete_task',step_id=1,artifacts=['both.py']).metadata.get('step_receipt')
    read(call,'both.py');assert register(call,2,['both.py']).metadata['step_receipt']['stage_scope']['primary_paths']=={'both.py':['render']}


@pytest.mark.parametrize('flow,first,source',[('feature','new_function','def render(): return 1\n'),('bugfix','compute','def compute(:\n    return 1\n')])
def test_new_or_unparseable_symbol_does_not_fabricate_an_anchor(tmp_path,monkeypatch,flow,first,source):
    files(tmp_path,{'a.py':source,'unrelated.py':'def extra(): return 1\n','test_old.py':'def test_old(): assert True\n'})
    spec=staged_spec(tmp_path,first=first,flow=flow);rt,call=runtime(tmp_path,spec,monkeypatch);read(call,'a.py','unrelated.py')
    assert not register(call,0,['a.py','unrelated.py']).metadata.get('step_receipt')
    proof=register(call,0,['a.py']).metadata['step_receipt']['stage_scope']
    assert proof['mode']=='unresolved' and proof['primary_paths']=={}


def test_stale_read_evidence_does_not_bind_a_scope(tmp_path,monkeypatch):
    files(tmp_path,{'a.py':'def compute(): return 1\n','test_old.py':'def test_old(): assert True\n'})
    spec=staged_spec(tmp_path);rt,call=runtime(tmp_path,spec,monkeypatch);read(call,'a.py')
    (tmp_path/'a.py').write_text('def compute(): return 2\n',encoding='utf8')
    assert 'stale' in register(call,0,['a.py']).content
    assert rt.goal.progress.index==0
    read(call,'a.py');assert register(call,0,['a.py']).metadata.get('step_receipt')


def test_disconnected_same_name_definitions_are_not_all_granted(tmp_path,monkeypatch):
    files(tmp_path,{'a.py':'def compute(): return 1\n','legacy/a.py':'def compute(): return 2\n',
                    'app.py':'from a import compute\n','test_old.py':'def test_old(): assert True\n'})
    spec=staged_spec(tmp_path);rt,call=runtime(tmp_path,spec,monkeypatch);read(call,'a.py','legacy/a.py','app.py')
    assert 'Ambiguous disconnected definitions' in register(call,0,['a.py','legacy/a.py']).content
    assert register(call,0,['a.py']).metadata.get('step_receipt')


def test_stage_grants_and_dynamic_paired_test_evidence_compose(tmp_path,monkeypatch):
    from dataclasses import replace
    from intent.taxonomy import TestSubject
    from agent.verification.structured_pairs import snapshot_bytes
    files(tmp_path,{'a.py':'def compute(): return 1\n','b.py':'def render(): return "old"\n',
                    'test_old.py':'def test_old(): assert True\n', 'pytest.ini':'[pytest]\n'})
    original_bytes=(tmp_path/'a.py').read_bytes()
    original=staged_spec(tmp_path);tasks=original.plan.tasks[:-1]+(
        IntentTask('explain','read',depends_on=(3,),workflow='discovery'),
        IntentTask('write','create',depends_on=(4,),workflow='test_generation',
                   test_subjects=(TestSubject('', 'compute', (1,), 'regression'),)),
        IntentTask('test','run',depends_on=(5,),workflow='verification'))
    spec=replace(original,plan=TaskPlan(tasks));rt,call=runtime(tmp_path,spec,monkeypatch)
    read(call,'a.py','b.py');assert register(call,0,['a.py']).metadata.get('step_receipt')
    assert not call('write',path='a.py',content='def compute(): return 2\n').is_error
    assert snapshot_bytes(rt.goal.progress.implementation_baselines['1']['a.py'])==original_bytes
    assert call('complete_task',step_id=1,artifacts=['a.py']).metadata.get('step_receipt')
    read(call,'a.py','b.py');assert register(call,2,['b.py']).metadata.get('step_receipt')
    assert not call('write',path='b.py',content='def render(): return "new"\n').is_error
    assert call('complete_task',step_id=3,artifacts=['b.py']).metadata.get('step_receipt')
    read(call,'a.py');receipt=register(call,4,['test_generated.py']).metadata['step_receipt']
    assert receipt['bound_test_subjects'][0]['file']=='a.py'
    assert not call('write',path='test_generated.py',content='from a import compute\ndef test_regression(): assert compute()==2\n').is_error
    assert call('complete_task',step_id=5,artifacts=['test_generated.py']).metadata.get('step_receipt')
    result=call('run_tests');assert result.metadata.get('test_ok'),result.content
    pair=result.metadata['structured_pairs'][0]
    assert pair['verdict']=='distinguishes_change' and pair['reverted_files']==['a.py']
    call('goal_complete');assert rt.goal.outcome=='done'
    assert (tmp_path/'b.py').read_text(encoding='utf8')=='def render(): return "new"\n'
