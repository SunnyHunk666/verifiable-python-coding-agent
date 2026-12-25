"""Grounded same-turn file scopes; archived regression plus negative controls."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from intent.interpretation import interpret
from web.server import WebSession, resolve_structured_turn
from agent.goal_resolver import Goal


def claim(value, quote, **fields):
    return {'value': value, 'quote': quote, 'turn': 0, **fields}


def action(symbol, quote, owner, directive=None):
    return {'kind': claim('modify', directive or quote), 'targets': [claim(symbol, quote, file=owner)],
            'references': [], 'requirements': [], 'test_subjects': []}


def proposal(text, actions):
    return {'expression': claim('request', text), 'deliveries': [], 'actions': actions,
            'constraints': [], 'unresolved': []}


def model(data):
    client = Mock()
    client.chat.return_value = {'content': json.dumps(data, ensure_ascii=False) if isinstance(data, dict) else data}
    return client


@pytest.mark.parametrize('text, first, second, path', [
    ('在 a.py 中补全 f 函数，空列表返回 None；再补全 g 函数。', '在 a.py 中补全 f 函数', '再补全 g 函数', 'a.py'),
    ('修复 a.py 中的 f，空输入返回0；然后完善 g。', '修复 a.py 中的 f', '然后完善 g', 'a.py'),
    ('在 `pkg/a.py` 里先修改 `f` 函数；接着补全 `g` 函数。', '在 `pkg/a.py` 里先修改 `f` 函数', '接着补全 `g` 函数', 'pkg/a.py'),
    ('在 a.py 中补全 f 函数并补全 g 函数。', '在 a.py 中补全 f 函数', '并补全 g 函数', 'a.py'),
    ('在 a.py 中修改 f 函数。再完善 g 函数。', '在 a.py 中修改 f 函数', '再完善 g 函数', 'a.py'),
])
@pytest.mark.parametrize('second_owner_supplied', [True, False])
def test_same_scope_with_local_evidence(text, first, second, path, second_owner_supplied):
    data = proposal(text, [action('f', first, path), action('g', second, path if second_owner_supplied else '')])
    result = interpret(text, client=model(data))
    assert result.source == 'model', result.reason
    targets = [a.targets[0] for a in result.reading.actions]
    assert [(t.value, t.file) for t in targets] == [('f', path), ('g', path)]
    # Each resolved binding carries actual source evidence naming both file and symbol.
    assert all(path in t.quote and t.value in t.quote and t.quote in text for t in targets)


def test_explicit_scope_change_and_distinct_quotes():
    text = '在 a.py 中补全 f，再补全 g；在 b.py 中修复 f，再修改 h。'
    data = proposal(text, [action('f', '在 a.py 中补全 f', 'a.py'), action('g', '再补全 g', 'a.py'),
                           action('f', '在 b.py 中修复 f', 'b.py'), action('h', '再修改 h', 'b.py')])
    r = interpret(text, client=model(data))
    assert r.source == 'model', r.reason
    assert [(a.targets[0].value, a.targets[0].file) for a in r.reading.actions] == [('f','a.py'),('g','a.py'),('f','b.py'),('h','b.py')]
    data['actions'][-1]['targets'][0]['file'] = 'a.py'
    assert interpret(text, client=model(data)).source == 'invalid_model'


def test_qualified_symbol_continuation_within_proven_scope():
    text = '在 a.py 中补全 Clock.parse；再补全 Clock.format。'
    d = proposal(text, [action('Clock.parse', '在 a.py 中补全 Clock.parse', 'a.py'),
                        action('Clock.format', '再补全 Clock.format', '')])
    r = interpret(text, client=model(d))
    assert r.source == 'model', r.reason
    assert [(a.targets[0].value, a.targets[0].file) for a in r.reading.actions] == [
        ('Clock.parse', 'a.py'), ('Clock.format', 'a.py')]
    d['actions'][1]['targets'][0]['file'] = 'b.py'
    assert interpret(text, client=model(d)).source == 'invalid_model'


@pytest.mark.parametrize('text, quote, owner', [
    ('在 a.py 中补全 f，再补全 g。', '再补全 g', 'b.py'),
    ('在 a.py 和 b.py 中补全 f，再补全 g。', '再补全 g', 'a.py'),
    ('在 a.py 中补全 f，再补全 g；在 b.py 中补全 f，再补全 g。', '再补全 g', 'a.py'),
    ('参考 a.py，再补全 g。', '再补全 g', 'a.py'),
    ('在 a.py 中补全 f；查看 b.py，再补全 g。', '再补全 g', 'a.py'),
    ('在 a.py 中补全 f；检查其他模块返回值，再补全 g。', '再补全 g', 'a.py'),
    ('在 a.py 中补全 f；再解释 h，再补全 g。', '再补全 g', 'a.py'),
    ('不要在 a.py 中补全 f；再补全 g。', '再补全 g', 'a.py'),
    ('在 a.py 中补全 f 只是示例；再补全 g。', '再补全 g', 'a.py'),
    ('在 a.py 中补全 f；再补全 g 参考 b.py。', '再补全 g', 'a.py'),
    ('在 a.py 中补全 f；补全 g。', '补全 g', 'a.py'),
    ('在 a.py 中补全 f；再补全 g2。', '再补全 g', 'a.py'),
    ('在 a.py.bak 中补全 f；再补全 g。', '再补全 g', 'a.py'),
    ('在 src/a.py 中补全 f；再补全 g。', '再补全 g', 'a.py'),
    ('```text\n在 a.py 中补全 f\n```\n再补全 g。', '再补全 g', 'a.py'),
    ('`在 a.py 中补全 f`，再补全 g。', '再补全 g', 'a.py'),
    ('在 a.py 中补全 f；\n> 示例内容\n再补全 g。', '再补全 g', 'a.py'),
    ('在 a.py 中补全 f；再补全 g。', 'g', 'a.py'),
])
def test_unproven_or_ambiguous_continuation_is_not_a_file_binding(text, quote, owner):
    d = proposal(text, [action('g', quote, owner)])
    result = interpret(text, client=model(d))
    assert result.source == 'invalid_model', result


def test_no_new_history_or_reference_binding():
    text = '在 a.py 中补全 f，再补全 g。'
    d = proposal(text, [action('g', '再补全 g', 'a.py')])
    d['actions'][0]['references'] = d['actions'][0].pop('targets')
    d['actions'][0]['targets'] = []
    assert interpret(text, client=model(d)).source == 'invalid_model'
    d = proposal('再补全 g。', [action('g', '再补全 g', 'a.py')])
    assert interpret('再补全 g。', ('在 a.py 中补全 f',), client=model(d)).source == 'invalid_model'


def test_actual_recorded_rejection_reaches_goal_and_preserves_both_requirements(tmp_path):
    fixture = json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/symbol_scope_live_regression.json').read_text(encoding='utf-8'))
    text = fixture['request']
    client = model(fixture['raw_model_output'])
    (tmp_path / 'summaries.py').write_text('def average(values): pass\ndef span(values): pass\n', encoding='utf-8')
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tests/test_existing.py').write_text('def test_existing(): pass\n', encoding='utf-8')
    reading, decision = resolve_structured_turn(text, tmp_path, WebSession(), client_factory=lambda: client)
    assert reading.source == 'model', reading.reason
    assert isinstance(decision, Goal), decision
    assert decision.spec.write_scope == ('summaries.py',) or list(decision.spec.write_scope) == ['summaries.py']
    assert [t.workflow for t in decision.spec.plan.tasks] == ['feature','verification']
    task = decision.spec.plan.tasks[0]
    assert {r.target_symbol for r in task.requirements} == {'average','span'}
    assert any(r.target_symbol == 'average' and 'None' in r.value for r in task.requirements)
    assert any(r.target_symbol == 'span' and '0' in r.value for r in task.requirements)
