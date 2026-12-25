"""Failure-injected end-to-end controls for the structured closeout tail."""
import json
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from openai import APIConnectionError, APITimeoutError
from httpx import Request

from agent.create_agent import _build_agent, ChatNode
from agent.goal_resolver import Goal
from core.request_budget import RequestBudget, RequestBudgetExceeded, request_budget
from evals.dev_acceptance.structured_cases import SCENARIOS
from evals.dev_acceptance.structured_grader import setup, grade, MULTI_TESTS
from evals.metrics import MetricsCollector
from tools.executor import ToolCall
from web.server import WebSession, resolve_structured_turn


FIXTURES=json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/structured_closeout_live_regressions.json').read_text(encoding='utf-8'))


def setup_runtime(tmp_path,monkeypatch,id):
    s=next(s for s in SCENARIOS if s.id==id);root=tmp_path/'workspace';setup(s,root)
    monkeypatch.setenv('OPENCLAW_SANDBOX_ROOT',str(root));monkeypatch.setenv('OPENCLAW_AUTO_COMMIT','0')
    fixture=FIXTURES[id]
    text=fixture['request']
    client=Mock();client.chat.return_value={'content':fixture['raw_model_output']}
    reading,decision=resolve_structured_turn(text,root,WebSession(),client_factory=lambda:client)
    assert reading.source=='model' and isinstance(decision,Goal),decision
    rt=_build_agent(root,root);rt.goal.reset(decision.spec.objective,decision.spec)
    rt.context['metrics_collector']=MetricsCollector();rt.context['closeout_deadline']=time.monotonic()+45
    return s,root,rt


def call(rt,name,**args):
    result=rt.executor.execute(ToolCall(f'{name}-{time.monotonic_ns()}',name,args))
    assert not result.is_error,result.content
    return result


def prepare_multi(s,rt,last_submitted=True,bad_pair=False):
    files={s.case.module:s.case.oracle,**dict(s.extra_oracles),**MULTI_TESTS[s.id]}
    if bad_pair:files['tests/test_orders.py']='from orders import subtotal\ndef test_callable(): assert callable(subtotal)\n'
    for index,task in enumerate(rt.goal.spec.plan.tasks[:-1]):
        assert task.mutating and task.target_file in files
        call(rt,'write',path=task.target_file,content=files[task.target_file])
        if not last_submitted and index==len(rt.goal.spec.plan.tasks)-2:break
        result=call(rt,'complete_task',step_id=index,artifacts=[task.target_file])
        assert result.metadata.get('step_receipt'),result.content


def expire(rt,tmp_path,monkeypatch,kind='budget'):
    calls=[]
    budget=RequestBudget(0,tmp_path/'requests.jsonl',lambda:rt.goal.progress.index)
    def fail(**kwargs):
        calls.append(1)
        if kind=='connection':raise APIConnectionError(request=Request('POST','https://example.invalid'))
        if kind=='provider_timeout':raise APITimeoutError(request=Request('POST','https://example.invalid'))
        budget.remaining()
    monkeypatch.setattr('agent.runtime.chat_node.call_llm',fail)
    token=request_budget.set(budget)
    try:return ChatNode(rt.context).exec(None)
    finally:
        request_budget.reset(token)
        assert len(calls)==1
        assert 'active_closeout_deadline' not in rt.context


def runtime_events(rt):
    return [e for step in rt.context['metrics_collector'].trace for e in step.get('runtime_events',[])]


@pytest.mark.parametrize('last_submitted',[True,False])
def test_multi_file_failure_recovers_exact_tail(tmp_path,monkeypatch,last_submitted):
    s,root,rt=setup_runtime(tmp_path,monkeypatch,'structured-feature-two-files')
    prepare_multi(s,rt,last_submitted)
    assert rt.goal.progress.index==(4 if last_submitted else 3)
    assert expire(rt,tmp_path,monkeypatch,'provider_timeout' if last_submitted else 'budget')[0]=='goal_done'
    assert rt.goal.outcome=='done' and rt.goal.progress.completed==[0,1,2,3,4]
    assert rt.goal.completion['trigger']=='verified_plan_after_model_timeout'
    result=grade(s,root,tmp_path/'grader');assert result['passed'],result['reason']
    events=runtime_events(rt);names=[e['tool'] for e in events if e.get('kind')=='model_failure_closeout_tool']
    assert names==(['run_tests'] if last_submitted else ['run_tests','complete_task','run_tests'])
    assert any(e.get('kind')=='automatic_completion' and e['completion_gate']['status']=='approved' for e in events)


def test_existing_green_pending_receipt_recovers_without_rerun(tmp_path,monkeypatch):
    s,root,rt=setup_runtime(tmp_path,monkeypatch,'structured-feature-histogram')
    call(rt,'write',path=s.case.module,content=s.case.oracle)
    assert call(rt,'run_tests').metadata['test_ok']
    assert rt.goal.progress.index==0
    assert expire(rt,tmp_path,monkeypatch,'connection')[0]=='goal_done'
    assert rt.goal.outcome=='done' and rt.goal.completion['trigger']=='verified_plan_after_model_failure'
    assert [e['tool'] for e in runtime_events(rt) if e.get('kind')=='model_failure_closeout_tool']==['complete_task']


@pytest.mark.parametrize('case',['missing_artifact','stale_green','short_budget','unknown_effect','known_red'])
def test_incomplete_or_invalid_evidence_is_not_auto_approved(tmp_path,monkeypatch,case):
    s,root,rt=setup_runtime(tmp_path,monkeypatch,'fix-empty-mean') if case=='known_red' else setup_runtime(tmp_path,monkeypatch,'structured-feature-histogram')
    # A known full-suite failure at the last mutating step is not retried
    # or converted into a receipt just because the model is unavailable.
    if case=='known_red':
        call(rt,'write',path=s.case.module,content='def mean(values): return -1\n')
        assert not call(rt,'run_tests').metadata['test_ok']
    elif case!='missing_artifact':
        call(rt,'write',path=s.case.module,content=s.case.oracle)
    if case=='stale_green':
        assert call(rt,'run_tests').metadata['test_ok']
        (root/'README.md').write_text('external edit',encoding='utf8')
    elif case=='short_budget':rt.context['closeout_deadline']=time.monotonic()+1
    elif case=='unknown_effect':rt.goal.recovery_uncertain=True
    with pytest.raises(RequestBudgetExceeded):expire(rt,tmp_path,monkeypatch)
    assert rt.goal.outcome!='done' and rt.goal.progress.index==0
    assert not any(e.get('kind')=='model_failure_closeout_tool' for e in runtime_events(rt))


def test_empty_last_test_is_not_auto_registered(tmp_path,monkeypatch):
    s,root,rt=setup_runtime(tmp_path,monkeypatch,'structured-tests-leap')
    call(rt,'write',path=s.tests[0],content='def test_trivial(): assert True\n')
    with pytest.raises(RequestBudgetExceeded):expire(rt,tmp_path,monkeypatch)
    assert rt.goal.outcome!='done' and rt.goal.progress.index==0
    assert not any(e.get('kind')=='model_failure_closeout_tool' for e in runtime_events(rt))


def test_failed_pair_is_not_approved_or_retried(tmp_path,monkeypatch):
    s,root,rt=setup_runtime(tmp_path,monkeypatch,'structured-feature-two-files')
    prepare_multi(s,rt,bad_pair=True)
    with pytest.raises(RequestBudgetExceeded):expire(rt,tmp_path,monkeypatch)
    assert rt.goal.outcome!='done'
    assert [e['tool'] for e in runtime_events(rt) if e.get('kind')=='model_failure_closeout_tool']==['run_tests']


def test_earlier_pending_delivery_is_not_skipped(tmp_path,monkeypatch):
    s,root,rt=setup_runtime(tmp_path,monkeypatch,'structured-feature-two-files')
    call(rt,'write',path=s.case.module,content=s.case.oracle)
    with pytest.raises(RequestBudgetExceeded):expire(rt,tmp_path,monkeypatch)
    assert rt.goal.progress.index==0 and rt.goal.outcome!='done'
    assert not any(e.get('kind')=='model_failure_closeout_tool' for e in runtime_events(rt))
