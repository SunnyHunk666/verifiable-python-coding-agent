"""P0 regression: replay the nine real P1 routing rejections, no model requests."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent.create_agent import _build_agent, goal_message
from agent.goal_resolver import Goal
from evals.dev_acceptance.discovery_cases import DISCOVERY_CASES
from evals.dev_acceptance.discovery_specialized_grader import setup
from evals.dev_acceptance.discovery_specialized_eval import route_check
from intent.direct_plan import extract_action_boundary
from evals.legacy_direct_plan import _rules
from intent.taxonomy import IntentTask
from tools.executor import ToolCall
from web.server import WebSession, _decision_payload, resolve_structured_turn


FIXTURES=json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/discovery_p1_boundary_regressions.json').read_text(encoding='utf8'))


def find(id):return next(c for c in DISCOVERY_CASES if c.id==id)


@pytest.mark.parametrize('fixture',FIXTURES,ids=lambda f:f"r{f['repeat_index']}-{f['id']}")
def test_archived_scope_unresolved_now_yields_the_intended_deferred_goal(tmp_path,fixture):
    case=find(fixture['id']);root=tmp_path/'workspace';setup(case,root)
    client=Mock();client.chat.return_value={'content':fixture['raw_model_output']}
    reading,goal=resolve_structured_turn(fixture['request'],root,WebSession(),client_factory=lambda:client)
    assert reading.source=='model' and isinstance(goal,Goal),goal
    assert goal.spec.write_scope==() and goal.spec.read_scope==('.',)
    assert [t.workflow for t in goal.spec.plan.tasks if t.mutating]==[s.workflow for s in case.stages]
    checked=route_check(case,_decision_payload(goal)['spec']);assert checked['matches'],checked
    if case.kind=='test_generation':
        assert extract_action_boundary(fixture['request']).allowed=={'analysis','test_generation'}
        assert not any(t.workflow in ('bugfix','feature') for t in goal.spec.plan.tasks)


@pytest.mark.parametrize('text,allowed',[
    ('仅修改实际实现并在 tests 目录新增回归测试（文件名自定）',{'bugfix','feature','test_generation'}),
    ('只修改实际实现并新增测试',{'bugfix','feature','test_generation'}),
    ('仅修改实际实现并在 `tests` 目录新增回归测试（文件名自定）',{'bugfix','feature','test_generation'}),
    ('只修复当前实现并在 tests 目录编写回归测试',{'bugfix','test_generation'}),
    ('只在 tests 目录新增测试，定位现用实现',{'analysis','test_generation'}),
    ('定位实际使用的实现，只在 tests 目录新增测试，不改实现',{'analysis','test_generation'}),
    ('只在 tests 目录新增测试，不要定位现用实现',{'test_generation'}),
    ('只给 a.py 写一个单元测试，命名沿用约定',{'test_generation'}),
    ('只运行已有测试，定位现用实现',{'analysis','verification'}),
    ('只解释如何修改实现并在 tests 目录新增测试',{'analysis'}),
    ('仅修改实际实现并不新增测试',{'bugfix','feature'}),
    ('仅修改实际实现并不新增测试，再写一个回归测试',{'bugfix','feature'}),
    ('仅修改实际实现并在 tests 目录不新增测试',{'bugfix','feature'}),
    ('仅修改实际实现并在 tests 目录不要新增测试，再写一个回归测试',{'bugfix','feature'}),
    ('只修改实际实现并阅读已有测试',{'bugfix','feature','analysis'}),
    ('只修改实现并参考新增测试的示例',{'bugfix','feature'}),
    ('只在 tests 目录新增测试，定位现用实现，不允许修改任何文件',{'analysis'}),
    ('仅修改实际实现并在 tests 目录新增回归测试，不修改任何文件',set()),
    ('只在 tests 目录新增测试，参考以下内容：\n> 修改实际实现并新增测试',{'test_generation'}),
])
def test_explicit_boundary_atoms_do_not_expand_forbidden_writes(text,allowed):
    boundary=extract_action_boundary(text);assert boundary.allowed==allowed
    # The shadow planner and the actual structured route share action limits.
    _,rules_boundary=_rules(text);assert rules_boundary.allowed==allowed
    for flow in {'bugfix','feature','test_generation'}-allowed:
        with pytest.raises(ValueError,match='workflow exceeds'):
            boundary.check(IntentTask('fix' if flow=='bugfix' else 'write','modify' if flow!='test_generation' else 'create',target_file='a.py',workflow=flow))


def test_readonly_protection_is_not_removed_by_coordinated_scope():
    b=extract_action_boundary('仅修改实际实现并在 tests 目录新增回归测试。reference.py 别动。')
    assert b.protected_files==('reference.py',)
    with pytest.raises(ValueError,match='protected file'):
        b.check(IntentTask('fix','modify',target_file='reference.py',workflow='bugfix'))


@pytest.mark.parametrize('test_only',[False,True])
def test_discovery_prompt_and_tool_feedback_are_stage_specific(tmp_path,monkeypatch,test_only):
    case=find('discovery-tests-window' if test_only else 'discovery-fix-shipping');root=tmp_path/'workspace';setup(case,root)
    monkeypatch.setenv('OPENCLAW_SANDBOX_ROOT',str(root))
    from intent.interpretation import Claim,Action,Reading,Interpretation,Operand
    from agent.planning.interpretation_router import resolve_interpretation
    if test_only:
        text='给 metrics/window.py 编写单元测试。'
        reading=Reading(Claim('request',text),actions=(Action(Claim('write_tests','编写单元测试'),
                        test_subjects=(Operand('metrics/window.py','metrics/window.py'),)),))
        goal=resolve_interpretation(text,Interpretation('model',reading),root)
    else:
        text=case.request
        goal=resolve_interpretation(text,Interpretation('model',Reading(Claim('request',text),actions=(Action(Claim('modify',text)),))),root)
    assert isinstance(goal,Goal)
    rt=_build_agent(root,root);rt.goal.reset(text,goal.spec)
    def call(name,**args):return rt.executor.execute(ToolCall(name,name,args))
    prompt=goal_message(rt.goal)['content']
    assert 'complete_task(step_id=0, write_paths=[...]' in prompt
    assert 'Omit artifacts (or use an empty list)' in prompt
    assert 'complete_task(step_id=0, artifacts=[...])' not in prompt
    assert 'When final artifacts are ready, submit one ordered tool batch' not in prompt
    assert 'Register only paths needed by the immediately following step' in prompt
    selected='tests/test_new.py' if test_only else 'shipping/rates.py'
    subject='metrics/window.py' if test_only else selected
    assert call('write',path=selected,content='wrong').is_error
    assert not call('read',path=subject).is_error
    # Reproduce the actual first attempt from P1. A nonempty artifacts list
    # remains rejected, with a specific code and the next exact call shape.
    rejected=call('complete_task',step_id=0,artifacts=[subject],write_paths=[selected],evidence='located relevant source')
    assert 'Omit artifacts or pass []' in rejected.content
    assert rejected.metadata['step_rejection']['code']=='discovery_artifacts_not_allowed'
    assert rt.goal.progress.index==0 and call('write',path=selected,content='wrong').is_error
    for args,code in [({'evidence':'locate'},'discovery_write_paths_required'),({'write_paths':[selected]},'discovery_evidence_required'),
                      ({'write_paths':[selected],'evidence':'locate','require_passing_tests':True},'discovery_verification_not_ready')]:
        r=call('complete_task',step_id=0,**args);assert r.metadata['step_rejection']['code']==code
        assert rt.goal.progress.index==0
    assert not call('complete_task',step_id=0,write_paths=['../bad.py'],evidence='outside').metadata.get('step_receipt')
    accepted=call('complete_task',step_id=0,artifacts=[],write_paths=[selected],evidence='located relevant source')
    assert accepted.metadata['step_receipt']['write_paths']==[selected] and rt.goal.progress.index==1
    assert 'complete_task(step_id=1, artifacts=[...]); omit write_paths' in accepted.content
    next_prompt=goal_message(rt.goal)['content']
    assert 'complete_task(step_id=1, artifacts=[...])' in next_prompt
    assert 'Omit artifacts (or use an empty list)' not in next_prompt
    assert call('write',path='app.py',content='wrong').is_error
    assert call('complete_task',step_id=1,write_paths=[selected]).metadata.get('step_rejection')
