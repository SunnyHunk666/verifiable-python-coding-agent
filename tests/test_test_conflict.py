"""A red test-only task must not be approved or spin until max_iterations."""
import hashlib
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from agent.create_agent import _build_agent, _review_test_conflict, goal_message, run_goal
from agent.goal_resolver import Goal
from agent.verification.test_conflict import current_test_conflict, REVIEW_ROUNDS, TEST_ONLY_GUIDANCE
from evals.dev_acceptance.discovery_transfer_cases import HOLDOUT_CASES
from evals.dev_acceptance.discovery_specialized_grader import grade, setup
from evals.metrics import MetricsCollector
from tests.test_test_delivery import runtime_case
from tools.executor import ToolCall
from web.server import resolve_structured_turn, WebSession

FIXTURE=json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/test_conflict_regression.json').read_text(encoding='utf8'))


def call(rt,tool,**args):
    import uuid
    return rt.executor.execute(ToolCall(uuid.uuid4().hex,tool,args))


def archived_runtime(tmp_path,monkeypatch):
    c=next(c for c in HOLDOUT_CASES if c.id==FIXTURE['id']);root=tmp_path/'workspace';setup(c,root)
    monkeypatch.setenv('OPENCLAW_SANDBOX_ROOT',str(root));monkeypatch.setenv('OPENCLAW_AUTO_COMMIT','0')
    monkeypatch.setenv('PATH',str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])
    client=Mock();client.chat.return_value={'content':FIXTURE['raw_model_output']}
    _,goal=resolve_structured_turn(FIXTURE['request'],root,WebSession(),client_factory=lambda:client)
    assert isinstance(goal,Goal),goal
    rt=_build_agent(root,root);rt.goal.reset(goal.spec.objective,goal.spec);rt.context['metrics_collector']=MetricsCollector()
    source=c.stages[0].subject;name=FIXTURE['test_file']
    if rt.goal.progress.current.workflow=='analysis':
        assert not call(rt,'read',path=source).is_error
        assert call(rt,'complete_task',step_id=0,evidence='located implementation').metadata.get('step_receipt')
    assert rt.goal.progress.current.workflow=='discovery'
    assert not call(rt,'read',path=source).is_error
    step=rt.goal.progress.index
    assert call(rt,'complete_task',step_id=step,write_paths=[name],evidence='test active implementation').metadata.get('step_receipt')
    assert not call(rt,'write',path=name,content=FIXTURE['generated_tests']).is_error
    assert call(rt,'complete_task',step_id=step+1,artifacts=[name]).metadata.get('step_receipt')
    return c,root,rt


def events(rt):return [e for s in rt.context['metrics_collector'].trace for e in s.get('runtime_events',[])]


def test_actual_archived_red_test_exits_after_two_model_review_turns(tmp_path,monkeypatch):
    case,root,rt=archived_runtime(tmp_path,monkeypatch)
    file=root/FIXTURE['test_file'];before=file.read_bytes();production=(root/case.stages[0].subject).read_bytes()
    replies=[{'role':'assistant','content':'','tool_calls':[{'id':'run-red','type':'function','function':{'name':'run_tests','arguments':'{}'}}]},
             {'role':'assistant','content':'These tests fail because the implementation and the requirement differ.'},
             {'role':'assistant','content':'The tests still fail. The implementation is read-only.'}]
    requests=[]
    def model(**kwargs):
        requests.append(kwargs.get('messages'))
        assert replies,'The runtime requested another model turn after bounded review'
        return replies.pop(0)
    monkeypatch.setattr('agent.runtime.chat_node.call_llm',model)
    assert TEST_ONLY_GUIDANCE in goal_message(rt.goal)['content']
    run_goal(rt.flow,rt.goal,max_iterations=20,runtime=rt)
    assert len(requests)==3 and not replies
    assert rt.goal.outcome=='blocked' and not rt.goal.active and not rt.goal.recovery_uncertain
    assert file.read_bytes()==before and (root/case.stages[0].subject).read_bytes()==production
    report=rt.goal.completion;ev=report['verification']['test_conflict']
    assert ev['kind']=='unresolved_test_failure' and ev['semantic_verdict']=='undetermined'
    assert ev['failed_count']==FIXTURE['previous_failed_count'] and ev['review_rounds']==REVIEW_ROUNDS
    assert ev['trigger']=='unchanged_test_failure' and not report['verification']['current']
    assert ev['artifacts'][FIXTURE['test_file']]==hashlib.sha256(before).hexdigest()
    assert ev['subjects'][0]['file']==case.stages[0].subject
    assert rt.goal.progress.index==ev['step_id']  # red test not marked delivered
    assert any(e['kind']=='test_conflict_closeout' and e['status']=='blocked' for e in events(rt))
    trace=rt.context['metrics_collector'].trace
    assert sum(t['name']=='run_tests' for s in trace for t in s.get('tool_calls',[]))==1
    assert not any(e['kind']=='automatic_completion' and e.get('completion_gate',{}).get('status')=='approved' for e in events(rt))
    from evals.experiment_metrics import attempt_observations, summarize_attempts
    (tmp_path/'trace.json').write_text(json.dumps(trace),encoding='utf8')
    agent={'outcome':'blocked','completion':report}
    obs=attempt_observations(tmp_path,agent)
    assert obs['test_conflict_events']=={'review':2,'blocked':1}
    totals=summarize_attempts([{'agent':{**agent,'observations':obs},'artifact_passed':False,'workflow_done':False}])
    assert totals['test_conflict_blockers']=={'unchanged_test_failure':1}
    assert totals['joint_success_rate']['numerator']==0
    # The independent success grade is intentionally unchanged.
    result=grade(case,root,tmp_path/'grader');assert not result['passed'] and not result['scope_violations']


def simple(tmp_path,monkeypatch,body='from a import value\ndef test_expected(): assert value==2\n'):
    rt,do,name=runtime_case(tmp_path,monkeypatch)
    rt.context['metrics_collector']=MetricsCollector()
    assert not do('write',path=name,content=body).is_error
    return rt,do,name


def test_repeated_full_red_same_content_not_reset_by_revision_increment(tmp_path,monkeypatch):
    rt,do,name=simple(tmp_path,monkeypatch);ledger=rt.context['verify_ledger']
    assert do('run_tests').metadata['test_ok'] is False
    first=current_test_conflict(rt.goal,ledger);assert first and first['failed_count']==1
    assert not _review_test_conflict(rt.context,'one') and rt.goal.active
    assert do('run_tests',force=True).metadata['test_ok'] is False
    second=current_test_conflict(rt.goal,ledger);assert second['revision']>first['revision'] and second['workspace_sha256']==first['workspace_sha256']
    assert not _review_test_conflict(rt.context,'two') and rt.goal.active
    assert _review_test_conflict(rt.context,'three') and rt.goal.outcome=='blocked'


def test_fixable_test_gets_review_and_green_can_complete(tmp_path,monkeypatch):
    rt,do,name=simple(tmp_path,monkeypatch);ledger=rt.context['verify_ledger']
    assert do('run_tests').metadata['test_ok'] is False
    assert not _review_test_conflict(rt.context,'one')
    assert not _review_test_conflict(rt.context,'two')
    # A valid correction is allowed up to the end of the next tool batch.
    assert not do('write',path=name,content='from a import value\ndef test_expected(): assert value==1\n').is_error
    assert current_test_conflict(rt.goal,ledger) is None
    assert not _review_test_conflict(rt.context,'edited') and rt.goal.active
    assert do('run_tests').metadata['test_ok']
    assert do('complete_task',step_id=0,artifacts=[name]).metadata.get('step_receipt')
    do('goal_complete');assert rt.goal.outcome=='done' and not rt.goal.completion['verification'].get('test_conflict')


def test_noop_write_cannot_reset_review_allowance_after_fresh_red(tmp_path,monkeypatch):
    rt,do,name=simple(tmp_path,monkeypatch);ledger=rt.context['verify_ledger']
    assert do('run_tests').metadata['test_ok'] is False
    assert not _review_test_conflict(rt.context,'first')
    content=(tmp_path/name).read_text(encoding='utf8')
    for i in range(REVIEW_ROUNDS):
        result=do('write',path=name,content=content);assert not result.is_error and result.metadata.get('unchanged')
        # Invalidated execution evidence cannot itself authorize termination.
        assert current_test_conflict(rt.goal,ledger) is None
        assert not _review_test_conflict(rt.context,f'no-op-{i}')
        assert do('run_tests').metadata['test_ok'] is False
        stopped=_review_test_conflict(rt.context,f'red-{i}')
        assert stopped==(i==REVIEW_ROUNDS-1)
    assert rt.goal.outcome=='blocked'


def test_new_red_content_gets_new_review_allowance(tmp_path,monkeypatch):
    rt,do,name=simple(tmp_path,monkeypatch)
    do('run_tests');assert not _review_test_conflict(rt.context,'first')
    assert not _review_test_conflict(rt.context,'review')
    do('write',path=name,content='from a import value\ndef test_expected(): assert value==3\n')
    do('run_tests');assert not _review_test_conflict(rt.context,'new-red')
    assert rt.goal.active and rt.goal.test_conflict_guard.review_rounds==0


@pytest.mark.parametrize('condition',['targeted','setup_error','collection_error','existing_test_failure','external_edit','restored','uncertain','partial_file_changes','no_test_change','empty_body','skipped','strict_xpass','mixed_failing_existing'])
def test_uncertain_or_non_call_phase_evidence_cannot_trigger_conflict(tmp_path,monkeypatch,condition):
    rt,do,name=runtime_case(tmp_path,monkeypatch);root=tmp_path.resolve();ledger=rt.context['verify_ledger']
    body='from a import value\ndef test_expected(): assert value==2\n'
    if condition=='setup_error':body='import pytest\n@pytest.fixture\ndef fail(): raise RuntimeError("fixture")\ndef test_expected(fail): assert fail==2\n'
    if condition=='collection_error':body='import nonexistent_demo_package\ndef test_expected(): assert True\n'
    if condition=='empty_body':body='def test_empty(): assert True\n'
    if condition=='skipped':body='import pytest\n@pytest.mark.skip\ndef test_expected(): assert False\n'
    if condition=='strict_xpass':body='import pytest\nfrom a import value\n@pytest.mark.xfail(strict=True)\ndef test_expected(): assert value==1\n'
    if condition in ('existing_test_failure','mixed_failing_existing'):(root/'test_old.py').write_text('def test_old(): assert False\n',encoding='utf8')
    if condition=='existing_test_failure':body='from a import value\ndef test_expected(): assert value==1\n'
    if condition!='no_test_change':assert not do('write',path=name,content=body).is_error
    do('run_tests',**({'paths':name} if condition=='targeted' else {}))
    if condition=='external_edit':(root/'a.py').write_text('value = 3\n',encoding='utf8')
    if condition=='restored':ledger.restore(ledger.snapshot())
    if condition=='uncertain':rt.goal.recovery_uncertain=True
    if condition=='partial_file_changes':rt.goal.file_changes_partial=True
    assert current_test_conflict(rt.goal,ledger) is None
    assert not _review_test_conflict(rt.context,'invalid') and rt.goal.active


def test_explicit_blocked_attaches_actual_failure_evidence_not_model_claim(tmp_path,monkeypatch):
    rt,do,name=simple(tmp_path,monkeypatch);assert do('run_tests').metadata['test_ok'] is False
    out=do('goal_complete',status='blocked',reason='need expected behavior confirmed')
    assert out.metadata['completion_gate']['status']=='blocked'
    ev=rt.goal.completion['verification']['test_conflict'];assert ev['trigger']=='model_blocked' and ev['semantic_verdict']=='undetermined'


def test_unsupported_implementation_plan_not_conflict(tmp_path,monkeypatch):
    from tests.test_structured_failure_closeout import setup_runtime,call as run
    case,root,rt=setup_runtime(tmp_path,monkeypatch,'fix-empty-mean')
    run(rt,'write',path=case.case.module,content='def mean(values): return -1\n')
    assert not run(rt,'run_tests').metadata['test_ok']
    assert current_test_conflict(rt.goal,rt.context['verify_ledger']) is None
    assert not _review_test_conflict(rt.context,'no') and rt.goal.active


def test_explicit_final_run_is_required_validation_not_extra_write(tmp_path):
    from evals.conflict_acceptance import CASES
    from evals.dev_acceptance.discovery_specialized_eval import route_check
    from web.server import _decision_payload
    from intent.direct_plan import extract_action_boundary
    fixture=json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/test_conflict_final_run_regression.json').read_text(encoding='utf8'))
    root=tmp_path/'workspace';setup(CASES[1],root)
    client=Mock();client.chat.return_value={'content':fixture['raw_model_output']}
    _,goal=resolve_structured_turn(fixture['request'],root,WebSession(),client_factory=lambda:client)
    assert isinstance(goal,Goal),goal
    assert [t.workflow for t in goal.spec.plan.tasks]==['discovery','test_generation','verification']
    assert goal.spec.acceptance=='tests' and goal.spec.write_scope==()
    assert route_check(CASES[1],_decision_payload(goal)['spec'])['matches']
    assert extract_action_boundary(fixture['request']).allowed=={'test_generation'}


def test_final_verification_exception_does_not_override_no_execution_or_write_prohibition(tmp_path):
    from agent.planning.acceptance import _acceptance_for
    from agent.planning.interpretation_router import resolve_interpretation
    from agent.goal_resolver import Clarify
    from intent.interpretation import Claim,Operand,Action,Reading,Interpretation
    (tmp_path/'a.py').write_text('def f(): return 1\n',encoding='utf8');(tmp_path/'pytest.ini').write_text('[pytest]\n',encoding='utf8');(tmp_path/'tests').mkdir()
    assert _acceptance_for('修复现有模块不运行测试的问题','fix',tmp_path,tests_only=False)=='tests'
    for text in ('只在 tests 目录新增测试，不运行测试','只在 tests 目录新增测试，不执行测试'):
        assert _acceptance_for(text,'write',tmp_path,tests_only=True)=='none'
        actions=(Action(Claim('write_tests','只在 tests 目录新增测试'),test_subjects=(Operand('a.py','a.py'),)),
                 Action(Claim('run_tests','运行测试' if '运行' in text else '执行测试')))
        # The synthetic contradictory action is deliberately rejected rather
        # than using final verification as an exception to no-run intent.
        goal=resolve_interpretation(text,Interpretation('model',Reading(Claim('request',text),actions=actions)),tmp_path)
        assert isinstance(goal,Clarify),goal
