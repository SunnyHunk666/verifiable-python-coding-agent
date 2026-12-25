"""Reproduce the three observed transfer routing defects and boundary controls."""
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from agent.create_agent import _build_agent
from agent.goal_resolver import Goal, Clarify
from agent.planning.acceptance import _acceptance_for
from agent.planning.interpretation_router import resolve_interpretation
from evals.dev_acceptance.discovery_transfer_cases import HOLDOUT_CASES
from evals.dev_acceptance.discovery_specialized_grader import grade, setup
from evals.dev_acceptance.discovery_specialized_eval import route_check
from intent.action_semantics import explicit_edit_kind, explicit_reproduction, modify_semantics
from intent.direct_plan import extract_action_boundary
from evals.legacy_direct_plan import _rules
from intent.interpretation import Action, Claim, Operand, Reading, Interpretation
from intent.taxonomy import IntentTask
from tools.executor import ToolCall
from web.server import WebSession, _decision_payload, resolve_structured_turn

FIXTURES=json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/discovery_transfer_route_regressions.json').read_text(encoding='utf8'))


@pytest.mark.parametrize('fixture',FIXTURES,ids=lambda f:f['id'])
def test_real_reply_produces_correct_plan_and_delivers_through_runtime(tmp_path,monkeypatch,fixture):
    case=next(c for c in HOLDOUT_CASES if c.id==fixture['id']);root=tmp_path/'workspace';setup(case,root)
    client=Mock();client.chat.return_value={'content':fixture['raw_model_output']}
    reading,goal=resolve_structured_turn(fixture['request'],root,WebSession(),client_factory=lambda:client)
    assert reading.source=='model' and isinstance(goal,Goal),goal
    assert [t.workflow for t in goal.spec.plan.tasks]==fixture['expected_workflows']
    assert goal.spec.acceptance==fixture['expected_acceptance']
    assert goal.spec.write_scope==() and goal.spec.read_scope==('.',)
    assert route_check(case,_decision_payload(goal)['spec'])['matches']
    task=next(t for t in goal.spec.plan.tasks if t.mutating)
    if 'expected_symbol' in fixture:
        assert task.target_symbol==fixture['expected_symbol']
        assert task.requirements and all(r.target_symbol==task.target_symbol for r in task.requirements)
    if 'expected_subject' in fixture:
        assert task.test_subjects[0].symbol==fixture['expected_subject']
        assert task.test_subjects[0].file==''
        assert extract_action_boundary(fixture['request']).allowed=={'analysis','test_generation'}
    monkeypatch.setenv('OPENCLAW_SANDBOX_ROOT',str(root));monkeypatch.setenv('OPENCLAW_AUTO_COMMIT','0')
    monkeypatch.setenv('PATH',str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])
    rt=_build_agent(root,root);rt.goal.reset(goal.spec.objective,goal.spec);seq=iter(range(100))
    def call(name,**args):return rt.executor.execute(ToolCall(str(next(seq)),name,args))
    stage=case.stages[0];path,content=case.alternative[0]
    source=stage.subject if stage.workflow=='test_generation' else path
    assert call('write',path=path,content=content).is_error  # never before registration
    if rt.goal.progress.current.workflow=='analysis':
        assert not call('read',path=source).is_error
        assert call('complete_task',step_id=0,evidence='read the implementation definition').metadata.get('step_receipt')
    step=rt.goal.progress.index;assert rt.goal.progress.current.workflow=='discovery'
    assert not call('read',path=source).is_error
    assert call('complete_task',step_id=step,write_paths=[path],evidence='located the implementation or test destination').metadata.get('step_receipt')
    assert call('write',path='app.py',content='bad').is_error
    if stage.workflow=='test_generation':assert call('write',path=source,content='bad').is_error
    assert not call('write',path=path,content=content).is_error
    assert call('complete_task',step_id=step+1,artifacts=[path]).metadata.get('step_receipt')
    result=call('run_tests');assert result.metadata.get('test_ok'),result.content
    call('goal_complete');assert rt.goal.outcome=='done',rt.goal.block_reason
    assert grade(case,root,tmp_path/'grader')['passed']


@pytest.mark.parametrize('text,expected',[
    ('只修改负责该功能的实现模块',None),('仅修改真实实现模块',None),('修改 f 的实现',None),
    ('实现模块',None),('参考当前实现',None),('统一转小写',None),('不要修复旧版',None),
    ('修复建议',None),('修复后的代码',None),
    ('为当前实现模块增加可选参数','write'),('给现有实现添加一个功能','write'),
    ('给 a.py 的实现新增参数','write'),('在 `a.py` 中实现 f','write'),
    ('把当前函数补全','write'),('先实现一个解析器','write'),('再为订单标签新增一个前缀参数','write'),
    ('修复当前业务实现','fix'),('修复现用函数的错误','fix'),('修复不再增加的计数器','fix'),
    ('fix the parser','fix'),('implement a feature','write'),('fix.py 的作用',None),('add() 的定义',None),
    ('`实现` 是函数名',None),('> 实现一个新功能',None),
])
def test_grounded_edit_verb_not_noun_or_code(text,expected):assert explicit_edit_kind(text)==expected


def test_generic_location_cannot_promote_reference_file_or_ambiguous_symbols():
    q='只修改负责该功能的实现模块';generic=Operand('负责该功能的实现模块',q)
    for text,refs,requirements in [
        ('修复 f，参考 g()。'+q,(Operand('g','g()'),),(Claim('g()','g()'),)),
        ('修复 f() 和 g()。'+q,(Operand('f','f()'),Operand('g','g()')),(Claim('f()','f()'),Claim('g()','g()'))),
        ('修复 a.py 中的 f()。'+q,(Operand('f','a.py 中的 f()',file='a.py'),),(Claim('f()','f()'),)),
        ('修复 f。'+q,(Operand('f','f',turn=-1),),(Claim('f','f'),)),
        ('修复 f 参照 g()。'+q,(Operand('g','g()'),),(Claim('g()','g()'),)),
    ]:
        action=Action(Claim('modify',q),targets=(generic,),references=refs,requirements=requirements)
        kind,targets=modify_semantics(text,action,'fix');assert kind=='fix' and targets==(generic,)


def test_multi_action_local_feature_beats_global_repair(tmp_path):
    (tmp_path/'a.py').write_text('def f(): return 0\n',encoding='utf8');(tmp_path/'b.py').write_text('def g(): return 0\n',encoding='utf8')
    text='先修复 a.py 中的 f；再为 b.py 的 g 增加参数。'
    actions=(Action(Claim('modify','先修复 a.py 中的 f'),(Operand('f','a.py 中的 f',file='a.py'),)),
             Action(Claim('modify','再为 b.py 的 g 增加参数'),(Operand('g','b.py 的 g',file='b.py'),)))
    goal=resolve_interpretation(text,Interpretation('model',Reading(Claim('request',text),actions=actions)),tmp_path)
    assert isinstance(goal,Goal),goal
    assert [(t.workflow,t.target_file,t.target_symbol) for t in goal.spec.plan.tasks if t.mutating]==[('bugfix','a.py','f'),('feature','b.py','g')]


@pytest.mark.parametrize('text,expected',[
    ('复现并修复 a.py 的崩溃',True),('请先重现问题再修复',True),('修复错误，验证不再复现',True),
    ('修复错误后验证问题是否还会复现',True),('按照复现步骤验证问题',True),
    ('修复 bug 并复现问题',True),('先写一个最小复现脚本',True),('写一个能复现问题的测试',True),
    ('please reproduce the issue',True),('fix the parser and reproduce the bug',True),
    ('修复现用通讯录搜索',False),('修复现有实现',False),('修复现阶段问题',False),
    ('修复能复现的问题',False),('修复问题，复现步骤：输入空值',False),
    ('不需要复现，直接修复',False),('修复问题并不要复现',False),('修复问题后不要再复现',False),
    ('修复问题，参考这段说明：\n> 复现并修复',False),('修复 `复现` 函数',False),
    ('修复问题，参考 reproduce.py',False),('reproduce.py is a file',False),('reproduce() is a function',False),
    ('steps to reproduce: x',False),('do not reproduce the issue',False),
    ('请帮我'*40+'修复现用代码',False),
])
def test_reproduction_acceptance_requires_request(tmp_path,text,expected):
    (tmp_path/'pytest.ini').write_text('[pytest]\n',encoding='utf8')
    assert explicit_reproduction(text)==expected
    assert _acceptance_for(text,'fix',tmp_path,tests_only=False)==('repro' if expected else 'tests')


@pytest.mark.parametrize('text,allowed',[
    ('只在 tests 目录新增测试，定位真实实现',{'analysis','test_generation'}),
    ('只在 tests 目录新增测试，定位实际调用的实现模块',{'analysis','test_generation'}),
    ('只在 tests 目录新增测试，查找真正使用的函数',{'analysis','test_generation'}),
    ('只在 tests 目录新增测试，定位真实实现，不改实现',{'analysis','test_generation'}),
    ('只在 tests 目录新增测试，不要定位真实实现',{'test_generation'}),
    ('只在 tests 目录新增测试，参考定位真实实现的示例',{'test_generation'}),
    ('只在 tests 目录新增测试，参考以下说明：\n> 定位真实实现',{'test_generation'}),
    ('只在 tests 目录新增测试，定位真实实现，不允许修改任何文件',{'analysis'}),
])
def test_inspection_clause_adds_only_read_permission(text,allowed):
    boundary=extract_action_boundary(text);assert boundary.allowed==allowed
    _,shared=_rules(text);assert shared.allowed==allowed
    for flow in ('bugfix','feature'):
        with pytest.raises(ValueError,match='workflow exceeds'):
            boundary.check(IntentTask('fix' if flow=='bugfix' else 'write','modify',target_file='a.py',workflow=flow))
