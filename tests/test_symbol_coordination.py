"""Coordinated symbols must share only a cited, explicitly owned group."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent.goal_resolver import Goal
from intent.interpretation import interpret
from web.server import WebSession, resolve_structured_turn


def claim(value, quote, **extra):
    return {'value': value, 'quote': quote, 'turn': 0, **extra}


def reply(text, subjects, *, role='test_subjects'):
    action = {'kind': claim('write_tests' if role == 'test_subjects' else 'modify', text),
              'targets': [], 'references': [], 'test_subjects': [], 'requirements': []}
    action[role] = [claim(symbol, quote, file=owner) for symbol, quote, owner in subjects]
    return {'expression': claim('request', text), 'deliveries': [], 'actions': [action], 'constraints': [], 'unresolved': []}


def model(data):
    client = Mock()
    client.chat.return_value = {'content': json.dumps(data, ensure_ascii=False) if isinstance(data, dict) else data}
    return client


@pytest.mark.parametrize('text, quote, symbol, owner', [
    ('给 a.py 的 f 和 g 补测试。','a.py 的 f 和 g','g','a.py'),
    ('给 `pkg/a.py` 中的 `f` 与 `g` 编写测试。','`pkg/a.py` 中的 `f` 与 `g`','g','pkg/a.py'),
    ('给 a.py 的 f、g、h 补测试。','a.py 的 f、g、h','h','a.py'),
    ('给 a.py 的 f 函数以及 g 函数补测试。','a.py 的 f 函数以及 g 函数','g','a.py'),
    ('给 a.py 内的 f 及 g 两个函数都写测试。','a.py 内的 f 及 g','g','a.py'),
    ('给 a.py 的 f 和 g、b.py 的 h 和 i 写测试。','a.py 的 f 和 g','g','a.py'),
    ('给 a.py 的 f 和 g、b.py 的 h 和 i 写测试。','b.py 的 h 和 i','i','b.py'),
    ('给 a.py 的 f 和 g、`b.py` 的 h 和 i 写测试。','a.py 的 f 和 g','g','a.py'),
    ('给 a.py 的 Clock.parse 方法写测试。','a.py 的 Clock.parse','Clock.parse','a.py'),
    ('Write tests for Clock.parse in pkg/a.py.','Clock.parse in pkg/a.py','Clock.parse','pkg/a.py'),
    ('给 a.py 的 Clock.parse 和 Clock.format 补测试。','a.py 的 Clock.parse 和 Clock.format','Clock.format','a.py'),
    ('给 a.py 的 Clock.parse 和 Clock.format、b.py 的 Node.read 和 Node.write 写测试。','b.py 的 Node.read 和 Node.write','Node.write','b.py'),
    ('给 a.py 的 Clock.parse 和 Clock.format、b.py 的 Node.read 和 Node.write 写测试。','a.py 的 Clock.parse 和 Clock.format','Clock.format','a.py'),
])
@pytest.mark.parametrize('explicit_owner', [True, False])
def test_valid_coordinated_subjects(text, quote, symbol, owner, explicit_owner):
    result = interpret(text, client=model(reply(text, [(symbol, quote, owner if explicit_owner else '')])))
    assert result.source == 'model', result.reason
    subject, = result.reading.actions[0].test_subjects
    assert (subject.value, subject.file, subject.quote) == (symbol, owner, quote)


@pytest.mark.parametrize('role,text', [('targets','修改 a.py 的 f 和 g。'), ('references','参考 a.py 的 f 和 g，修改 b.py。')])
def test_binding_is_distinct_from_action_role(role,text):
    data = reply(text, [('g', 'a.py 的 f 和 g', 'a.py')], role=role)
    if role == 'references':
        data['actions'][0]['targets'] = [claim('b.py', '修改 b.py', file='')]
    result = interpret(text, client=model(data))
    assert result.source == 'model', result.reason
    assert getattr(result.reading.actions[0], role)[0].path == 'a.py'
    if role == 'references':
        assert result.reading.actions[0].targets[0].path == 'b.py'


@pytest.mark.parametrize('text, quote, symbol, owner', [
    ('给 a.py 的 f 和 g 补测试。','a.py 的 f 和 g','g','b.py'),
    ('给 a.py 的 f 和 g 补测试。','和 g','g','a.py'),
    ('给 a.py 的 f 和 g2 补测试。','a.py 的 f 和 g','g','a.py'),
    ('给 a.py.bak 的 f 和 g 补测试。','a.py.bak 的 f 和 g','g','a.py'),
    ('给 pkg/a.py 的 f 和 g 补测试。','a.py 的 f 和 g','g','a.py'),
    ('给 a.py 的 f 和 b.py 的 g 补测试。','a.py 的 f 和 b.py 的 g','g','a.py'),
    ('给 a.py 的 f 和 b.py 补测试。','a.py 的 f 和 b','b','a.py'),
    ('给 a.py 的 f 或 g 补测试。','a.py 的 f 或 g','g','a.py'),
    ('给 a.py 的 f、然后补全 g 补测试。','a.py 的 f、然后补全 g','g','a.py'),
    ('给 a.py 的 f 和 g 属于 b.py 的情况补测试。','a.py 的 f 和 g','g','a.py'),
    ('给 a.py 的 f 和 g in b.py 补测试。','a.py 的 f 和 g','g','a.py'),
    ('给 a.py 的 f 和 g、b.py 的 f 和 g 补测试。','a.py 的 f 和 g、b.py 的 f 和 g','g','a.py'),
    ('给 a.py 的 f 和 g 补测试，另给 b.py 的 h 和 g 补测试。','给 a.py 的 f 和 g 补测试，另给 b.py 的 h 和 g','g','a.py'),
    ('给 a.py 的 f 补测试；再给 g 补测试。','a.py 的 f 补测试；再给 g','g','a.py'),
    ('给 `a.py 的 f 和 g` 这个例子补测试。','a.py 的 f 和 g','g','a.py'),
    ('```text\na.py 的 f 和 g\n```\n给 g 补测试。','a.py 的 f 和 g','g','a.py'),
    ('> a.py 的 f 和 g\n给 g 补测试。','a.py 的 f 和 g','g','a.py'),
    ('给 a.py 的 f 和 g.foo 补测试。','a.py 的 f 和 g','g','a.py'),
    ('给 a.py 的 Clock.parse 补测试。','a.py 的 Clock.parse','Clock.parse','b.py'),
    ('给 a.py 的 Clock.parse 补测试。','a.py 的 Clock','Clock','a.py'),
    ('给 a.py 的 Clock.parse 补测试。','a.py 的 Clock.parse','parse','a.py'),
    ('给 a.py 的 Clock.parse_more 补测试。','a.py 的 Clock.parse','Clock.parse','a.py'),
    ('给 a.py 的 Clock.parse.inner 补测试。','a.py 的 Clock.parse','Clock.parse','a.py'),
    ('给 a.py.bak 的 Clock.parse 补测试。','a.py.bak 的 Clock.parse','Clock.parse','a.py'),
    ('给 a.py 的 Clock.parse 和 b.py 补测试。','a.py 的 Clock.parse 和 b.py','b.py','a.py'),
    ('给 `a.py 的 Clock.parse` 这个例子补测试。','a.py 的 Clock.parse','Clock.parse','a.py'),
    ('```text\na.py 的 Clock.parse\n```\n给 Clock.parse 补测试。','a.py 的 Clock.parse','Clock.parse','a.py'),
    ('> a.py 的 Clock.parse\n给 Clock.parse 补测试。','a.py 的 Clock.parse','Clock.parse','a.py'),
    ('给 a.py 的 Clock.parse 和 b.py 的 Clock.parse 补测试。','a.py 的 Clock.parse 和 b.py 的 Clock.parse','Clock.parse','a.py'),
])
def test_ambiguous_or_unproven_owner_rejected(text,quote,symbol,owner):
    r = interpret(text, client=model(reply(text, [(symbol,quote,owner)])))
    assert r.source == 'invalid_model', r


def test_explicit_protected_reference_stays_nonwritable(tmp_path):
    text='参考 a.py 的 f 和 g，修改 b.py。a.py 别动。'
    data=reply(text,[('g','a.py 的 f 和 g','a.py')],role='references')
    data['actions'][0]['targets']=[claim('b.py','修改 b.py',file='')]
    data['constraints']=[claim('a.py 别动','a.py 别动')]
    for name in ('a.py','b.py'):(tmp_path/name).write_text('x=1\n',encoding='utf-8')
    r,d=resolve_structured_turn(text,tmp_path,WebSession(),client_factory=lambda:model(data))
    assert r.source=='model' and isinstance(d,Goal)
    assert set(d.spec.write_scope)=={'b.py'} and 'a.py' in d.spec.read_scope
    data['actions'][0]['targets']=[claim('g','a.py 的 f 和 g',file='a.py')]
    assert interpret(text,client=model(data)).source=='invalid_model'


def test_actual_archived_output_produces_goal_with_both_test_subjects(tmp_path):
    fixture=json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/symbol_coordination_live_regression.json').read_text(encoding='utf-8'))
    text=fixture['request']
    (tmp_path/'csv_fields.py').write_text('def escape_field(value): pass\ndef encode_row(fields): pass\n',encoding='utf-8')
    (tmp_path/'tests').mkdir();(tmp_path/'tests/test_existing.py').write_text('def test_existing(): pass\n',encoding='utf-8')
    r,d=resolve_structured_turn(text,tmp_path,WebSession(),client_factory=lambda:model(fixture['raw_model_output']))
    assert r.source=='model',r.reason
    assert isinstance(d,Goal),d
    assert not d.spec.write_scope and 'csv_fields.py' in d.spec.protected_files
    tasks=[t for t in d.spec.plan.tasks if t.workflow=='test_generation']
    subjects=[s for t in tasks for s in t.test_subjects]
    assert {(s.file,s.symbol,s.purpose) for s in subjects}=={('csv_fields.py','escape_field','general'),('csv_fields.py','encode_row','general')}
    assert sum(len(t.requirements) for t in tasks)==9
    assert all(t.workflow not in ('feature','bugfix') for t in d.spec.plan.tasks)
    assert d.spec.plan.tasks[-1].workflow=='verification'
