"""Qualified APIs are semantic symbols, not mandatory workspace paths."""
import json
from pathlib import Path
from unittest.mock import Mock
import pytest

from intent.file_operands import is_file_operand
from intent.interpretation import Operand, interpret
from agent.goal_resolver import Goal
from web.server import WebSession, resolve_structured_turn
from agent.create_agent import _build_agent
from tools.executor import ToolCall
from evals.dev_acceptance.structured_cases import SCENARIOS
from evals.dev_acceptance.structured_grader import setup


@pytest.mark.parametrize('name,quote,expected', [
    ('csv.reader','标准 csv.reader',False), ('os.path.join','调用 os.path.join',False),
    ('json.loads','json.loads',False), ('pathlib.Path','pathlib.Path',False),
    ('pkg.module.fn','pkg.module.fn',False), ('math.log','math.log(x)',False),
    ('math.log','math.log 函数',False), ('server.log','读取 server.log',True),
    ('a.py','a.py',True), ('src/io.py.bak','src/io.py.bak',True),
    ('io.py.bak','io.py.bak',True), ('a.py.custom','a.py.custom',False),
    ('settings.ini','settings.ini',True), ('data.csv','data.csv',True),
    ('src/settings.custom','src/settings.custom',True), ('settings.custom','文件 settings.custom',True),
    ('settings.custom','settings.custom 文件',True),('csv.reader','文件 csv.reader',True),
])
def test_operand_path_classification(name,quote,expected):
    assert is_file_operand(name,quote)==expected
    assert Operand(name,quote).path==(name if expected else '')


@pytest.mark.parametrize('index',[0,1])
def test_archived_csv_discovery_can_register_true_implementation(tmp_path,monkeypatch,index):
    s=next(s for s in SCENARIOS if s.id=='structured-fix-csv-discovery')
    root=tmp_path/'workspace';setup(s,root);monkeypatch.setenv('OPENCLAW_SANDBOX_ROOT',str(root))
    fixture=json.loads((Path(__file__).resolve().parents[1] / 'evals' / 'data/qualified_symbol_live_regression.json').read_text(encoding='utf-8'))[index]
    client=Mock();client.chat.return_value={'content':fixture['raw_model_output']}
    reading,goal=resolve_structured_turn(fixture['request'],root,WebSession(),client_factory=lambda:client)
    assert reading.source=='model' and isinstance(goal,Goal)
    assert goal.spec.plan.tasks[0].workflow=='discovery' and goal.spec.plan.tasks[0].target_file==''
    assert 'csv.reader' not in goal.spec.protected_files and not goal.spec.write_scope
    runtime=_build_agent(root,root);runtime.goal.reset(goal.spec.objective,goal.spec)
    def call(name,**kw):return runtime.executor.execute(ToolCall(name,name,kw))
    assert call('write',path='export_rows.py',content='x=1').is_error
    assert not call('read',path='export_rows.py').is_error
    receipt=call('complete_task',step_id=0,write_paths=['export_rows.py'],evidence='Read the CSV implementation.')
    assert receipt.metadata.get('step_receipt'),receipt.content
    assert runtime.goal.progress.index==1
    assert call('write',path='README.md',content='unrelated').is_error
    assert not call('write',path='export_rows.py',content=s.case.oracle).is_error


def test_qualified_api_reference_is_not_a_discovery_subject():
    text='修复 CSV 导出问题，参考 csv.reader 的行为。'
    data={'expression':{'value':'request','quote':text,'turn':0},'deliveries':[], 'constraints':[], 'unresolved':[],
          'actions':[{'kind':{'value':'modify','quote':'修复 CSV 导出问题','turn':0},'targets':[],
                      'references':[{'value':'csv.reader','quote':'参考 csv.reader','turn':0,'file':''}]}]}
    client=Mock();client.chat.return_value={'content':json.dumps(data,ensure_ascii=False)}
    r=interpret(text,client=client)
    assert r.source=='model' and r.reading.actions[0].references[0].path==''
