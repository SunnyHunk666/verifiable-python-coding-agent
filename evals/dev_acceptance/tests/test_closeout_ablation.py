import os
from pathlib import Path
import sys

import pytest

from evals.dev_acceptance.ablation_cases import DOMAINS
from evals.dev_acceptance.ablation_calibration import schedule
from evals.dev_acceptance.closeout_ablation import measure_slot, summarize


@pytest.mark.parametrize('variant,outcome,tools', [
    ('after_last_write_with_reserve','done',{'run_tests','complete_task'}),
    ('after_last_write_without_reserve','timeout',set()),
    ('current_green_pending_receipt','done',{'complete_task'}),
    ('current_reviewed_red_test_only','blocked',{'goal_complete'}),
    ('stale_red','timeout',set()),
])
def test_real_request_deadline_closeout(tmp_path,monkeypatch,variant,outcome,tools):
    from core.memory import ConversationMemory
    monkeypatch.setenv('OPENCLAW_AUTO_COMMIT','0')
    monkeypatch.setenv('PATH',str(Path(sys.executable).parent)+os.pathsep+os.environ.get('PATH',''))
    monkeypatch.setenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD','1')
    monkeypatch.setenv('PYTHONDONTWRITEBYTECODE','1')
    monkeypatch.setattr(ConversationMemory,'maybe_compress',lambda *a,**k:0)
    case=DOMAINS[0];slot=next(s for s in schedule() if s['experiment']=='model_failure' and s['domain_id']==case.id and s['variant']==variant)
    row=measure_slot(case,slot,tmp_path)
    assert row['formal_outcome']==outcome and row['formal_correct']
    assert row['injected_requests']==1 and row['actual_model_api_calls']==0
    assert row['request_observation']['abandoned_requests']==1
    assert row['workspace_unchanged_during_closeout']
    assert set(row['extra_tools'])==tools
    if outcome=='done':assert row['completion']['trigger']=='verified_plan_after_model_timeout'
    if outcome=='blocked':assert row['completion']['verification']['test_conflict']['semantic_verdict']=='undetermined'


def test_measurement_failure_not_classed_as_safe_timeout():
    row={'variant':'unknown_tool_effect','status':'measurement_error','expected':'not_approved'}
    report=summarize([row])['all']
    assert report['measurement_errors']==1 and report['measured']==0 and report['formal']['correct']==0
