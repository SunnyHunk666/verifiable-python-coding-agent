"""Creation roles/cardinality: actual archived model replies and boundary controls."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from agent.contracts import PlanProgress, scope_for
from agent.create_agent import _build_agent, _current_requirements
from agent.goal_resolver import Goal, Clarify
from agent.planning.interpretation_router import resolve_interpretation
from evals.dev_acceptance.discovery_cases import DISCOVERY_CASES
from evals.dev_acceptance.discovery_specialized_grader import setup, grade
from evals.dev_acceptance.discovery_specialized_eval import route_check
from intent.interpretation import Claim, Operand, Action, Reading, Interpretation
from intent.taxonomy import TaskPlan
from tools.executor import ToolCall
from web.server import WebSession, _decision_payload, resolve_structured_turn

FIXTURES=json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/discovery_creation_regressions.json').read_text(encoding='utf8'))


def case():return next(c for c in DISCOVERY_CASES if c.id=='discovery-feature-new-helper')


def runtime(root,goal,monkeypatch):
    monkeypatch.setenv('OPENCLAW_SANDBOX_ROOT',str(root));monkeypatch.setenv('OPENCLAW_AUTO_COMMIT','0')
    monkeypatch.setenv('PATH',str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])
    rt=_build_agent(root,root);rt.goal.reset(goal.spec.objective,goal.spec);seq=iter(range(100))
    def call(name,**args):return rt.executor.execute(ToolCall(str(next(seq)),name,args))
    return rt,call


@pytest.mark.parametrize('fixture',FIXTURES,ids=lambda f:f"round-{f['repeat_index']}")
def test_archived_directory_member_variants_collapse_to_one_artifact(tmp_path,monkeypatch,fixture):
    c=case();root=tmp_path/'workspace';setup(c,root)
    client=Mock();client.chat.return_value={'content':fixture['raw_model_output']}
    _,goal=resolve_structured_turn(fixture['request'],root,WebSession(),client_factory=lambda:client)
    assert isinstance(goal,Goal),goal
    assert [t.workflow for t in goal.spec.plan.tasks]==['discovery','feature','verification']
    task=goal.spec.plan.tasks[1]
    assert task.target_file=='' and goal.spec.write_scope==() and task.target_symbol=='normalize_label'
    assert task.creation_scope.directory=='helpers' and task.creation_scope.file_count==1
    original_values={r['value'] for t in fixture['previous_tasks'] for r in t.get('requirements',[])}
    assert original_values<={r.value for r in task.requirements}
    assert route_check(c,_decision_payload(goal)['spec'])['matches']
    assert TaskPlan.from_dict(goal.spec.plan.to_dict()).to_dict()==goal.spec.plan.to_dict()
    rt,call=runtime(root,goal,monkeypatch)
    assert 'helpers' in _current_requirements(rt.goal) and 'exactly 1' in _current_requirements(rt.goal)
    assert not call('ls',path='helpers').is_error and not call('ls',path='utils').is_error
    def register(paths):return call('complete_task',step_id=0,write_paths=paths,evidence='existing module convention')
    for bad in (['helpers/a.py','helpers/b.py'],['helpers/a.py','helpers/a.py'],['utils/a.py'],['helpers/common.py'],['../outside.py']):
        assert not register(bad).metadata.get('step_receipt'),bad
        assert rt.goal.progress.index==0
    selected='helpers/alternate_module.py'
    r=register([selected]);assert r.metadata['step_receipt']['write_paths']==[selected]
    assert scope_for(goal.spec,rt.goal.progress.current,rt.goal.progress).write==(selected,)
    state=deepcopy(rt.goal.progress.to_dict());rt.goal.progress=PlanProgress.from_dict(goal.spec.plan,state)
    for bad in (['helpers/a.py','helpers/b.py'],['utils/a.py']):
        forged=deepcopy(state);forged['receipts']['0']['write_paths']=bad
        with pytest.raises(ValueError):PlanProgress.from_dict(goal.spec.plan,forged)
    assert call('write',path='helpers/common.py',content='bad').is_error
    assert call('write',path='helpers/second.py',content='bad').is_error
    assert not call('write',path=selected,content=dict(c.alternative)['helpers/normalization.py']).is_error
    assert call('complete_task',step_id=1,artifacts=[selected]).metadata.get('step_receipt')
    assert call('run_tests').metadata.get('test_ok');call('goal_complete');assert rt.goal.outcome=='done'
    assert grade(c,root,tmp_path/'grader')['passed']


def root_project(root):
    for name in ('helpers','tools','tests'):(root/name).mkdir(exist_ok=True)
    (root/'tests/test_existing.py').write_text('def test_old(): assert True\n',encoding='utf8')


def resolve(root,text,actions):
    reading=Reading(Claim('request',text),actions=tuple(actions))
    return resolve_interpretation(text,Interpretation('model',reading),root)


def op(value,quote=None,file=''):return Operand(value,quote or value,file=file)


def create(quote,targets,requirements=()):
    return Action(Claim('create',quote),tuple(targets),requirements=tuple(Claim(q,q) for q in requirements))


def test_one_module_multiple_member_requirements_are_preserved(tmp_path):
    root_project(tmp_path)
    directive='在 helpers 目录新建一个 Python 模块';text=directive+'，提供 f() 和 g()。f() 返回 1；g() 返回 2。'
    goal=resolve(tmp_path,text,[create(directive,[op('helpers',directive),op('f','提供 f()'),op('g','g()')],['f() 返回 1','g() 返回 2'])])
    assert isinstance(goal,Goal),goal
    task=goal.spec.plan.tasks[1];assert len(goal.spec.plan.tasks)==3 and task.target_symbol==''
    assert {(r.value,r.target_symbol) for r in task.requirements}>={('f() 返回 1','f'),('g() 返回 2','g')}
    assert task.creation_scope.file_count==1 and task.creation_scope.directory=='helpers'


def test_explicit_plural_modules_remain_distinct_with_separate_obligations(tmp_path):
    root_project(tmp_path)
    directive='在 helpers 目录新建两个 Python 模块，分别实现 f() 和 g()';text=directive+'。f() 返回 1；g() 返回 2。'
    goal=resolve(tmp_path,text,[create(directive,[op('helpers',directive),op('f','f()'),op('g','g()')],['f() 返回 1','g() 返回 2'])])
    assert isinstance(goal,Goal),goal
    tasks=goal.spec.plan.tasks
    assert [t.workflow for t in tasks]==['discovery','feature','discovery','feature','verification']
    for i,symbol in ((1,'f'),(3,'g')):
        assert tasks[i].target_symbol==symbol and tasks[i].creation_scope.file_count==1
        assert tasks[i].creation_scope.directory=='helpers'
        other='g' if symbol=='f' else 'f'
        assert not any(r.value.startswith(other+'() 返回') for r in tasks[i].requirements)


def test_independent_create_actions_and_directories_do_not_merge(tmp_path):
    root_project(tmp_path)
    a='在 helpers 目录新建一个模块';b='在 tools 目录新建一个模块';text=a+'，提供 f()；然后'+b+'，提供 g()。'
    goal=resolve(tmp_path,text,[create(a,[op('helpers',a),op('f','提供 f()')]),create(b,[op('tools',b),op('g','提供 g()')])])
    assert isinstance(goal,Goal),goal
    assert [(t.target_symbol,t.creation_scope.directory) for t in goal.spec.plan.tasks if t.mutating]==[('f','helpers'),('g','tools')]


def test_duplicate_model_rows_for_same_explicit_artifact_merge_only_before_discovery(tmp_path):
    root_project(tmp_path);directive='在 helpers 目录新建一个模块';member='新模块提供 g()';text=directive+'，提供 f()。'+member+'。'
    goal=resolve(tmp_path,text,[create(directive,[op('helpers',directive),op('f','提供 f()')]),create(member,[op('g',member)])])
    assert isinstance(goal,Goal),goal
    assert [t.workflow for t in goal.spec.plan.tasks]==['discovery','feature','verification']
    assert {r.target_symbol for r in goal.spec.plan.tasks[1].requirements}>={'f','g'}


@pytest.mark.parametrize('case_type',['separate','files','plural_ambiguous','outside','missing_dir'])
def test_conflicting_or_unproven_grouping_clarifies(tmp_path,case_type):
    root_project(tmp_path)
    if case_type=='separate':
        directive='在 helpers 目录新建一个模块';text=directive+'，提供 f()、g()，分别验收。';targets=[op('f','f()'),op('g','g()')]
    elif case_type=='files':
        directive='新建一个模块，文件 a.py 和 b.py';text=directive;targets=[op('a.py'),op('b.py')]
    elif case_type=='plural_ambiguous':
        directive='在 helpers 目录新建两个模块';text=directive+'，提供 f()。';targets=[op('f','f()')]
    else:
        name='../outside' if case_type=='outside' else 'missing';directive=f'在 {name} 目录新建一个模块';text=directive+'，提供 f()。';targets=[op(name,directive),op('f','f()')]
    goal=resolve(tmp_path,text,[create(directive,targets)])
    assert isinstance(goal,Clarify),goal


def test_same_directory_name_as_real_function_is_not_dropped(tmp_path):
    root_project(tmp_path);directive='在 helpers 目录新建一个模块';text=directive+'，提供 helpers()。'
    goal=resolve(tmp_path,text,[create(directive,[op('helpers',directive),op('helpers','提供 helpers()')])])
    assert isinstance(goal,Goal),goal
    assert goal.spec.plan.tasks[1].target_symbol=='helpers' and goal.spec.plan.tasks[1].creation_scope.directory=='helpers'


def test_reference_directory_is_not_a_creation_destination(tmp_path):
    root_project(tmp_path)
    directive='新建一个模块';reference='在 tools 目录查看示例';text=reference+'，'+directive+'，提供 f()。'
    action=Action(Claim('create',directive),(op('f','f()'),),references=(op('tools',reference),))
    goal=resolve(tmp_path,text,[action])
    assert isinstance(goal,Goal),goal
    assert goal.spec.plan.tasks[1].creation_scope.directory==''
    assert goal.spec.plan.tasks[1].creation_scope.file_count==1


def test_omitted_directory_is_recovered_from_adjacent_user_instruction(tmp_path):
    root_project(tmp_path)
    directive='新建一个模块';text='在 helpers 目录'+directive+'，提供 f()。'
    goal=resolve(tmp_path,text,[create(directive,[op('f','f()')])])
    assert isinstance(goal,Goal),goal
    assert goal.spec.plan.tasks[1].creation_scope.directory=='helpers'


def test_root_directory_and_quoted_example_do_not_confuse_creation_scope(tmp_path):
    root_project(tmp_path);directive='在根目录新建一个模块';text=directive+'，提供 f()。\n> 在 helpers 目录新建两个模块作为示例'
    goal=resolve(tmp_path,text,[create(directive,[op('f','f()')])])
    assert isinstance(goal,Goal),goal
    assert goal.spec.plan.tasks[1].creation_scope.directory=='.' and goal.spec.plan.tasks[1].creation_scope.file_count==1


def test_named_artifact_and_explicit_member_clause_do_not_create_second_file(tmp_path):
    root_project(tmp_path);directive='新建 helpers/labels.py';member='该模块提供 f()';text=directive+'，'+member+'。'
    goal=resolve(tmp_path,text,[create(directive,[op('helpers/labels.py'),op('f',member)])])
    assert isinstance(goal,Goal),goal
    assert [t.workflow for t in goal.spec.plan.tasks]==['feature','verification']
    assert goal.spec.write_scope==('helpers/labels.py',) and goal.spec.plan.tasks[0].target_symbol=='f'
