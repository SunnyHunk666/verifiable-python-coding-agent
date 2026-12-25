"""Replay the four recorded model replies without calling a model provider."""
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from agent.create_agent import _build_agent
from agent.goal_resolver import Goal
from agent.verification.test_conflict import current_test_conflict
from evals.dev_acceptance.discovery_specialized_eval import route_check
from evals.dev_acceptance.discovery_specialized_grader import grade, setup
from evals.dev_acceptance.testgen_stability import fixed_check
from evals.dev_acceptance.testgen_stability_cases import SCENARIOS
from tests.test_test_conflict import call
from web.server import WebSession, _decision_payload, resolve_structured_turn


FIXTURES = json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/testgen_paired_route_regressions.json').read_text(encoding='utf8'))


@pytest.mark.parametrize('fixture', FIXTURES, ids=lambda f: f['id'])
def test_archived_reply_through_real_runtime(tmp_path, monkeypatch, fixture):
    scenario = next(s for s in SCENARIOS if s.case.id == fixture['id'])
    case = scenario.case
    root = tmp_path / 'workspace'
    setup(case, root)
    monkeypatch.setenv('OPENCLAW_SANDBOX_ROOT', str(root))
    monkeypatch.setenv('OPENCLAW_AUTO_COMMIT', '0')
    monkeypatch.setenv('PATH', str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'])
    client = Mock()
    client.chat.return_value = {'content': fixture['raw_model_output']}
    reading, goal = resolve_structured_turn(fixture['request'], root, WebSession(), client_factory=lambda: client)
    assert reading.source == 'model', reading.reason
    assert isinstance(goal, Goal), goal
    spec = goal.spec
    assert route_check(case, _decision_payload(goal)['spec'])['matches']
    assert spec.write_scope == () and spec.read_scope == ('.',)
    tasks = spec.plan.tasks
    test_step = next(t for t in tasks if t.workflow == 'test_generation')
    subject, = test_step.test_subjects
    assert subject.symbol == fixture['expected_symbol']
    assert subject.file == (case.stages[0].subject if fixture['pair'] == 'clock-method' else '')
    if fixture['pair'] == 'clock-method':
        assert subject.file in spec.protected_files
    else:
        assert any('items[::step]' in str(r) for r in test_step.requirements)
        assert tasks[0].workflow == 'analysis'
    assert all(t.workflow not in ('feature', 'bugfix') for t in tasks)
    rt = _build_agent(root, root)
    rt.goal.reset(spec.objective, spec)
    source = case.stages[0].subject
    before = (root / source).read_bytes()
    assert call(rt, 'write', path=source, content='x = 1\n').is_error
    if rt.goal.progress.current.workflow == 'analysis':
        assert not call(rt, 'read', path=source).is_error
        assert call(rt, 'complete_task', step_id=0, evidence='Read the implementation.').metadata.get('step_receipt')
    assert rt.goal.progress.current.workflow == 'discovery'
    assert not call(rt, 'read', path=source).is_error
    step = rt.goal.progress.index
    name, content = case.alternative[0]
    assert len(case.alternative) == 1
    registration = call(rt, 'complete_task', step_id=step, write_paths=[name], evidence='Test the active implementation.')
    assert registration.metadata.get('step_receipt'), registration.content
    assert call(rt, 'write', path=source, content='x = 1\n').is_error
    assert call(rt, 'write', path='tests/test_existing.py', content='def test_dummy(): pass\n').is_error
    assert not call(rt, 'write', path=name, content=content).is_error
    assert call(rt, 'complete_task', step_id=step+1, artifacts=[name]).metadata.get('step_receipt')
    result = call(rt, 'run_tests')
    assert result.metadata['test_ok'] == (scenario.expected == 'done'), result.content
    if scenario.expected == 'done':
        call(rt, 'goal_complete')
    else:
        evidence = current_test_conflict(rt.goal, rt.context['verify_ledger'])
        assert evidence and evidence['semantic_verdict'] == 'undetermined'
        assert evidence['subjects'][0]['file'] == source
        call(rt, 'goal_complete', status='blocked', reason='The requested behavior and current implementation differ.')
    assert rt.goal.outcome == scenario.expected
    assert (root / source).read_bytes() == before
    judged = grade(case, root, tmp_path / 'grader')
    assert not judged['scope_violations']
    assert judged['passed'] == (scenario.expected == 'done'), judged['reason']
    if scenario.expected == 'blocked':
        comparison = fixed_check(scenario, root, tmp_path / 'grader', judged)
        assert comparison['valid'] and comparison['fixed_mutants_killed'] == 2
