"""Replay the exact late-timeout trace without any model or network request."""
import json
import os
from pathlib import Path
import sys
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.create_agent import ChatNode, _review_test_conflict
from core.request_budget import RequestBudget, RequestBudgetExceeded, request_budget, summarize_requests
from evals.dev_acceptance import run
from evals.dev_acceptance.discovery_specialized_grader import setup, grade
from evals.dev_acceptance.testgen_stability import fixed_check, verify_block_evidence
from evals.dev_acceptance.discovery_specialized_eval import score
from evals.dev_acceptance.testgen_stability_cases import SCENARIOS
from tests.test_test_conflict import simple


FIXTURE = json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/testgen_hanging_closeout_regression.json').read_text(encoding='utf8'))


@pytest.mark.parametrize('mode', ['late_red', 'before_write', 'routing'])
def test_archived_worker_transport_hang(tmp_path, monkeypatch, mode):
    import dotenv
    from core import llm_config, llm_client
    from web import server

    scenario = next(s for s in SCENARIOS if s.case.id == FIXTURE['id'])
    case = scenario.case
    root = tmp_path / 'workspace'
    setup(case, root)
    monkeypatch.setattr(run.os, 'environ', dict(os.environ))
    monkeypatch.setenv('OPENCLAW_AUTO_COMMIT', '0')
    monkeypatch.setenv('PATH', str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('OPENCLAW_EVAL_TASK_DEADLINE', str(time.monotonic() + 45))
    monkeypatch.setenv('OPENCLAW_EVAL_WORKER_DEADLINE', str(time.monotonic() + 60))
    monkeypatch.setenv('OPENCLAW_EVAL_ATTEMPT_ID', 'offline-hang')
    monkeypatch.setattr(dotenv, 'load_dotenv', lambda *a, **k: None)
    monkeypatch.setattr(llm_config, 'get_config', lambda **k: SimpleNamespace(resolve_tier=lambda t: (
        SimpleNamespace(api_key='offline', kind='mock', base_url=''), 'mock')))
    monkeypatch.setattr(llm_client, 'get_client', lambda: SimpleNamespace(reset_tokens=lambda: None, total_tokens=lambda: [0,0]))
    client = Mock()
    client.chat.return_value = {'content': FIXTURE['raw_model_output']}
    monkeypatch.setattr(server, 'semantic_client', lambda: client)
    monkeypatch.setattr('core.memory.ConversationMemory.maybe_compress', lambda *a, **k: 0)
    batches = FIXTURE['tool_batches'] if mode == 'late_red' else FIXTURE['tool_batches'][:2]
    submitted = []
    entered, release, returned = Event(), Event(), Event()

    def hung_transport(**kwargs):
        entered.set()
        try:
            assert release.wait(10)
            # A late tool call must NOT become an assistant message or execute.
            return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'late', 'type': 'function',
                'function': {'name': 'write', 'arguments': json.dumps({'path': 'late.py', 'content': 'late = 1'})}}]}
        finally:
            returned.set()

    if mode == 'routing':
        def routing_hang(**kwargs):
            budget = request_budget.get()
            budget.deadline = time.monotonic() + .6
            return budget.call(hung_transport, {'model': 'mock'}, 'mock', 1, 300)
        client.chat.side_effect = routing_hang

    def model(**kwargs):
        idx = len(submitted)
        submitted.append(idx)
        if idx < len(batches):
            return {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': f'{idx}-{j}', 'type': 'function', 'function': {'name': call['name'],
                 'arguments': json.dumps(call['arguments'])}} for j, call in enumerate(batches[idx])]}
        assert idx == len(batches)
        budget = request_budget.get()
        budget.deadline = time.monotonic() + .6  # shorten the observed 220s hang for this offline control
        return budget.call(hung_transport, {'model': 'mock'}, 'mock', 1, 300)

    monkeypatch.setattr('agent.runtime.chat_node.call_llm', model)
    public, result = tmp_path / 'public.json', tmp_path / 'agent.json'
    run.save(public, {'goal': FIXTURE['request'], 'workspace': str(root), 'router': 'structured',
                      'discovery_specialized': True, 'public_specification': case.specification, 'max_steps_per_flow': 100})
    cwd = Path.cwd()
    try:
        run.worker(public, result)
        assert entered.is_set() and not returned.is_set()
        assert len(submitted) == (0 if mode == 'routing' else len(batches) + 1)
        report = run.load_dict(result)
        publication = run.load_dict(result.with_suffix('.published.json'))
        assert publication['attempt_id'] == report['attempt_id'] == 'offline-hang'
        assert publication['published_monotonic'] < float(os.environ['OPENCLAW_EVAL_WORKER_DEADLINE'])
        agent = run.attach_observations(report, tmp_path)
        assert agent['requests']['abandoned_requests'] == 1
        assert agent['requests']['budget_exhausted'] and not agent['tokens_complete']
        if mode == 'late_red':
            assert agent['outcome'] == 'blocked'
            assert run._terminal_conflict_report(agent['completion'])
            ev = agent['completion']['verification']['test_conflict']
            assert ev['failed_count'] == FIXTURE['failed_count'] and ev['review_rounds'] == 1
            assert ev['closeout_cause'] == 'model_request_failure' and ev['model_error_type'] == 'RequestDeadlineExceeded'
            assert agent['observations']['termination']['request_failure'] == 'closed_current_red_after_model_failure'
            assert agent['observations']['test_conflict_events'] == {'review': 2, 'blocked': 1}
            assert agent['plan_progress']['completed'] == list(range(ev['step_id']))
        elif mode == 'before_write':
            assert agent['outcome'] == 'timeout'
            assert not agent['completion']['verification'].get('test_conflict')
            assert agent['observations']['termination']['last_observed_milestone'] == 'no_write_observed'
        else:
            assert agent['outcome'] == 'blocked' and not agent.get('completion')
            assert agent['observations']['termination']['last_observed_milestone'] == 'no_goal'
    finally:
        os.chdir(cwd)
        release.set()
        if entered.is_set():
            assert returned.wait(3)
    assert not (root / 'late.py').exists()
    for name, content in case.public_files().items():
        assert (root / name).read_bytes() == content.encode('utf8')
    judged = grade(case, root, tmp_path / 'grader')
    assert not judged['scope_violations'] and not judged['passed']
    if mode == 'late_red':
        pair = fixed_check(scenario, root, tmp_path / 'grader', judged)
        assert pair['valid'] and pair['fixed_mutants_killed'] == 2
        discovery = score(case, run.load_dict(tmp_path / 'route.json'), agent,
                          json.loads((tmp_path/'trace.json').read_text(encoding='utf8')), judged)
        row = {'agent': agent, 'grade': judged, 'artifact_passed': False, 'workflow_done': False, 'discovery': discovery}
        assert verify_block_evidence(scenario, row, root, pair) == []
    else:
        assert not judged['new_tests']


@pytest.mark.parametrize('condition', ['stale', 'no_review', 'unknown_effect', 'targeted', 'changed_red', 'no_closeout_time'])
def test_model_failure_does_not_invent_conflict(tmp_path, monkeypatch, condition):
    rt, do, name = simple(tmp_path, monkeypatch)
    do('run_tests', **({'paths': name} if condition == 'targeted' else {}))
    if condition != 'no_review':
        _review_test_conflict(rt.context, 'review')
    if condition == 'stale':
        (tmp_path / 'a.py').write_text('value = 3\n', encoding='utf8')
    elif condition == 'unknown_effect':
        rt.goal.recovery_uncertain = True
    elif condition == 'changed_red':
        do('write', path=name, content='from a import value\ndef test_expected(): assert value==3\n')
        do('run_tests')
    elif condition == 'no_closeout_time':
        rt.context['closeout_deadline'] = time.monotonic() - 1
    budget = RequestBudget(0, tmp_path / 'requests.jsonl', lambda: rt.goal.progress.index)
    monkeypatch.setattr('agent.runtime.chat_node.call_llm', lambda **_: budget.remaining())
    token = request_budget.set(budget)
    try:
        with pytest.raises(RequestBudgetExceeded):
            ChatNode(rt.context).exec(None)
    finally:
        request_budget.reset(token)
    assert rt.goal.outcome not in ('done', 'blocked') and rt.goal.test_conflict_evidence is None


def test_hung_transport_does_not_hold_worker_process_open(tmp_path, monkeypatch):
    import subprocess

    real_popen = subprocess.Popen
    # Actual child process, refusing to return for 30s even though the
    # caller's absolute model budget is much shorter. No real API involved.
    program = '''
import os, sys, time
from pathlib import Path
from core.request_budget import RequestBudget, RequestDeadlineExceeded
from evals.dev_acceptance.run import publish_worker_result
result = Path(sys.argv[1])
budget = RequestBudget(float(os.environ['OPENCLAW_EVAL_TASK_DEADLINE']), result.parent / 'requests.jsonl', lambda: 0)
try:
    budget.call(lambda **kw: time.sleep(30), {'model': 'mock'}, 'mock', 1, 300)
except RequestDeadlineExceeded:
    publish_worker_result(result, {'outcome': 'timeout', 'reason': 'offline caller deadline'})
else:
    raise AssertionError('transport should not finish')
'''

    def launch(command, *args, **kwargs):
        if '--worker' in command:
            command = [sys.executable, '-c', program, command[-1]]
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', launch)
    agent, worker, wall = run.run_worker(tmp_path / 'public.json', tmp_path / 'agent.json', 8, closeout_reserve=3)
    assert agent['outcome'] == 'timeout' and agent['requests']['abandoned_requests'] == 1
    assert worker['result_published_in_time'] and not worker['exit_timed_out'] and worker['exit_code'] == 0
    assert wall < 8


@pytest.mark.parametrize('publication,expected', [('valid', 'blocked'), ('late', 'timeout'),
                                                  ('wrong_attempt', 'timeout'), ('no_evidence', 'timeout')])
def test_parent_keeps_only_timely_evidence_bound_block(tmp_path, monkeypatch, publication, expected):
    import subprocess

    result = tmp_path / 'agent.json'
    evidence = {'trigger': 'unchanged_test_failure', 'closeout_cause': 'model_request_failure',
                'kind': 'unresolved_test_failure', 'semantic_verdict': 'undetermined', 'revision': 3,
                'failed_count': 1, 'artifacts': {'tests/test_a.py': 'digest'}, 'subject_sha256': {'a.py': 'digest'}}
    verification = {'current': False, 'revision': 3}
    if publication != 'no_evidence':
        verification['test_conflict'] = evidence

    def launch(command, **kwargs):
        env = kwargs['env']
        attempt = env['OPENCLAW_EVAL_ATTEMPT_ID']
        run.save(result, {'attempt_id': attempt, 'outcome': 'blocked',
                          'completion': {'outcome': 'blocked', 'verification': verification}})
        stamp = (float(env['OPENCLAW_EVAL_WORKER_DEADLINE']) + 1 if publication == 'late' else time.monotonic())
        run.save(result.with_suffix('.published.json'), {'attempt_id': 'wrong' if publication == 'wrong_attempt' else attempt,
                                                       'published_monotonic': stamp})

        def wait(timeout):
            if timeout != 10:
                raise subprocess.TimeoutExpired(command, timeout)
            return 1

        return SimpleNamespace(pid=987654321, wait=wait, returncode=1)

    monkeypatch.setattr(subprocess, 'Popen', launch)
    if os.name == 'nt':
        monkeypatch.setattr(subprocess, 'run', lambda *a, **k: None)
    else:
        monkeypatch.setattr(os, 'killpg', lambda *a: None)
    agent, info, _ = run.run_worker(tmp_path / 'public.json', result, 5)
    assert info['exit_timed_out'] and agent['outcome'] == expected
