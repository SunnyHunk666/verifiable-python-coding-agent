import pytest

from evals.dev_acceptance.ablation_cases import DOMAINS
from evals.dev_acceptance.ablation_calibration import schedule
from evals.dev_acceptance.gate_ablation import measure_slot, summarize


def test_summary_keeps_known_boundary_failures_and_measurement_errors():
    rows = [
        {'variant':'verified_alternative','status':'measured','expected':True,'control_approved':True,'formal_approved':True,'control_correct':True,'formal_correct':True},
        {'variant':'no_delivery','status':'measured','expected':False,'control_approved':True,'formal_approved':False,'control_correct':False,'formal_correct':True},
        {'variant':'incomplete_receipt','status':'measured','expected':False,'control_approved':True,'formal_approved':True,'control_correct':False,'formal_correct':False},
        {'variant':'stale_green','status':'measurement_error','expected':False},
    ]
    result = summarize(rows)
    assert result['all']['planned'] == 4
    assert result['all']['measured'] == 3
    assert result['all']['measurement_errors'] == 1
    assert result['all']['formal']['false_approval'] == 1
    assert result['live_completion_gate']['formal']['false_approval'] == 0
    assert result['in_memory_restore']['formal']['false_approval'] == 1
    assert result['known_boundary_challenges']['formal']['false_approval'] == 1


@pytest.mark.parametrize('variant,expected', [('verified_alternative',True),('unverified_delivery',False),('stale_green',False),('missing_test_step',False)])
def test_live_gate_observes_actual_state(tmp_path,monkeypatch,variant,expected):
    import os,sys
    from pathlib import Path
    monkeypatch.setenv('OPENCLAW_AUTO_COMMIT','0')
    monkeypatch.setenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD','1')
    monkeypatch.setenv('PATH',str(Path(sys.executable).parent)+os.pathsep+os.environ.get('PATH',''))
    def forbidden(*_,**__): raise AssertionError('No model in gate ablation')
    monkeypatch.setattr('agent.runtime.chat_node.call_llm',forbidden)
    case=DOMAINS[0]
    slot=next(s for s in schedule() if s['experiment']=='gate' and s['domain_id']==case.id and s['variant']==variant)
    result=measure_slot(case,slot,tmp_path)
    assert result['status']=='measured' and result['formal_approved'] is expected
    assert result['control_approved'] is True
    assert result['trace'][-1]['tool']=='goal_complete'
