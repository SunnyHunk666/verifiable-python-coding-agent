import json
from pathlib import Path
from types import SimpleNamespace

from core.request_budget import RequestBudget, summarize_requests
from evals.experiment_metrics import attempt_observations, summarize_attempts, fingerprint, ratio


def test_requests_cover_routing_execution_and_missing_usage(tmp_path):
    b = RequestBudget(None, tmp_path / 'requests.jsonl', lambda: None)
    b.phase = 'routing'
    b.emit('phase_start')
    usage = SimpleNamespace(input_tokens=20, output_tokens=3, input_tokens_details=SimpleNamespace(cached_tokens=8))
    b.call(lambda **_: SimpleNamespace(usage=usage), {'model':'fake'}, 'mock', 1, 10)
    b.emit('phase_end', elapsed_seconds=2)
    b.phase = 'execution'
    b.call(lambda **_: SimpleNamespace(usage=None), {'model':'fake'}, 'mock', 2, 10)
    b.emit('request_start', request_id=3, provider='mock', model='fake', attempt=1)
    r = summarize_requests(b.log_path)
    assert r['started'] == 3 and r['ended'] == 2 and r['usage_observed_requests'] == 1
    assert r['phase_metrics']['routing']['wall_seconds'] == 2
    assert r['phase_metrics']['routing']['input_tokens'] == 20
    assert r['cache_hit_rate'] == .4 and not r['usage_complete']
    assert r['retry_requests'] == 1 and len(r['in_flight']) == 1


def test_trace_dedup_and_stale_final_evidence(tmp_path):
    pair = {'step_id': 1, 'verdict': 'distinguishes_change'}
    tool = {'name': 'run_tests', 'structured_pairs': [pair], 'verification_reused': True, 'ordinary_verification_duration_ms': 10, 'paired_verification_duration_ms': 20}
    trace = [{'tool_calls': [tool, tool, {'name': 'complete_task', 'step_rejection': {'code':'missing'}}],
              'runtime_events': [{'kind':'automatic_completion', 'completion_gate':{'status':'approved'}}]}]
    (tmp_path/'trace.json').write_text(json.dumps(trace), encoding='utf-8')
    a = {'verification': {'dirty': True, 'revision': 2, 'verified_revision': 1, 'structured_pairs': {'revision': 1, 'rows':[pair]}}}
    o = attempt_observations(tmp_path, a)
    assert o['historical_evidence']['structured_pairs'] == [pair]
    assert o['final_evidence'] == {}
    assert o['verification_reuse'] == ratio(2,2)
    assert o['ordinary_verification_seconds'] == .02 and o['paired_verification_seconds'] == .04
    assert o['automatic_gate_statuses'] == {'approved':1}
    assert o['step_rejections'] == {'missing':1}
    a['verification'].update(dirty=False, verified_revision=2, structured_pairs={'revision':2,'rows':[pair]})
    assert attempt_observations(tmp_path,a)['final_evidence']['structured_pairs'] == [pair]


def test_quadrants_and_unknown_quality():
    def row(done, passed, **kw):
        return {'agent': {'outcome':'done' if done else 'timeout'}, 'artifact_passed':passed, 'workflow_done':done, **kw}
    rows = [row(True,True),row(True,False),row(False,True),row(False,False),row(False,False,measurement_error=True)]
    r=summarize_attempts(rows)
    assert r['eligible']==4 and r['joint_success_rate']==ratio(1,4)
    assert r['incorrect_completion_rate']==ratio(1,2)
    assert r['correct_incomplete_rate']==ratio(1,4)
    assert r['mutation_score']['rate'] is None and r['requests']['cache_hit_rate']['rate'] is None
    assert r['failures']['grader_error']==1


def test_source_fingerprint_excludes_reports_and_colocated_tests(tmp_path):
    (tmp_path/'agent').mkdir(); (tmp_path/'agent'/'a.py').write_text('x=1')
    (tmp_path/'evals'/'reports').mkdir(parents=True)
    (tmp_path/'agent'/'test_quality.py').write_text('x=1')
    before = fingerprint(tmp_path)
    (tmp_path/'evals'/'reports'/'fake.py').write_text('x=3')
    (tmp_path/'agent'/'tests').mkdir()
    (tmp_path/'agent'/'tests'/'__init__.py').touch()
    (tmp_path/'agent'/'tests'/'test_quality.py').write_text('x=3')
    assert fingerprint(tmp_path)==before
    (tmp_path/'agent'/'a.py').write_text('x=2')
    assert fingerprint(tmp_path)!=before
    changed = fingerprint(tmp_path)
    (tmp_path/'agent'/'test_quality.py').write_text('x=3')
    assert fingerprint(tmp_path)!=changed


def test_worker_records_routing_request_even_without_goal(tmp_path, monkeypatch):
    import os
    import dotenv
    from agent.goal_resolver import Clarify
    from core import llm_config
    from core.request_budget import request_budget
    from evals.dev_acceptance import run
    from evals.dev_acceptance.cases import CASES
    from evals.dev_acceptance.grader import setup
    from web import server

    workspace = tmp_path / 'workspace'
    setup(CASES[0], workspace)
    run.save(tmp_path / 'public.json', {'goal':'ambiguous request','workspace':str(workspace),'router':'structured'})
    monkeypatch.setattr(dotenv,'load_dotenv', lambda *a, **k: None)
    monkeypatch.setattr(llm_config,'get_config', lambda **k: SimpleNamespace(resolve_tier=lambda t: (SimpleNamespace(api_key='unused', kind='mock'), 'mock')))
    monkeypatch.setattr(run.os,'environ',dict(os.environ))
    def route(*args, **kwargs):
        budget = request_budget.get()
        assert budget.phase == 'routing'
        budget.call(lambda **kw: SimpleNamespace(usage=SimpleNamespace(prompt_tokens=9, completion_tokens=2)), {'model':'mock'}, 'mock',1,10)
        return SimpleNamespace(source='model',reason='ambiguous'), Clarify('Which file?', reason='ambiguous')
    monkeypatch.setattr(server,'resolve_structured_turn',route)
    cwd=Path.cwd()
    try:
        run.worker(tmp_path/'public.json',tmp_path/'agent.json')
    finally:
        os.chdir(cwd)
    r=summarize_requests(tmp_path/'requests.jsonl')
    assert r['started']==1 and r['phase_metrics']['routing']['input_tokens']==9
    assert r['phase_metrics']['routing']['wall_seconds'] >= 0
    report=run.attach_observations(run.load_dict(tmp_path/'agent.json'),tmp_path)
    assert report['outcome']=='blocked' and report['tokens']==[9,2]
    assert request_budget.get() is None


def test_web_meter_records_physical_calls_separately(tmp_path):
    from contextvars import ContextVar
    from evals.web_intent_acceptance import run_case
    from core.request_budget import request_budget
    current = ContextVar('test_current')
    class Fake:
        def chat(self, **kw):
            budget=request_budget.get()
            assert budget.phase=='routing'
            budget.call(lambda **kw: SimpleNamespace(usage=SimpleNamespace(prompt_tokens=7,completion_tokens=1)), {'model':'mock'},'mock',1,10)
            return {'content':'{}','usage':{'prompt_tokens':7,'completion_tokens':1}}
    class HTTP:
        def post(self,*a,**kw):
            current.get().chat()
            return SimpleNamespace(raise_for_status=lambda:None,json=lambda:{'decision':{'kind':'chat','reason':'chat'},'interpretation':{'source':'model','reading':{'deliveries':[]}}})
    row=run_case(HTTP(),tmp_path,{'id':'demo','turns':['hi'],'expected':{'route':'chat'}},1,current,Fake,None,False,tmp_path)
    assert row['model_calls']==1 and row['requests']['started']==1
    assert row['requests']['input_tokens']==7 and len(row['routing_turn_seconds'])==1
