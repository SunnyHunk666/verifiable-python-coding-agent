import os
import sys
from pathlib import Path

import pytest

from evals.dev_acceptance.ablation_cases import DOMAINS
from evals.dev_acceptance.ablation_calibration import schedule
from evals.dev_acceptance.paired_ablation import run_slot, summarize


@pytest.mark.parametrize('variant,control,formal,verdict', [
    ('reference',True,True,'distinguishes_change'),
    ('weak',True,False,'passes_both'),
    ('trivial',False,False,'passes_both'),
    ('skipped',False,False,'unusable_execution'),
])
def test_real_pair_isolated_from_shared_checks(tmp_path,monkeypatch,variant,control,formal,verdict):
    monkeypatch.setenv('PATH',str(Path(sys.executable).parent)+os.pathsep+os.environ.get('PATH',''))
    monkeypatch.setenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD','1')
    monkeypatch.setenv('PYTHONDONTWRITEBYTECODE','1')
    case=DOMAINS[0];slot=next(s for s in schedule() if s['experiment']=='paired_verification' and s['domain_id']==case.id and s['variant']==variant)
    row=run_slot(case,slot,tmp_path/'state')
    assert row['actual_pytest_trials']==3
    assert row['control_approved'] is control and row['formal_approved'] is formal
    assert all(r['pair']['verdict']==verdict for r in row['comparisons'].values())
    result=summarize([row])['all']
    assert result['incremental_rejections']==int(control and not formal)
    assert result['formal']['correct']==1
    if variant=='trivial': assert row['static']['issue']['code']=='empty_test_body'
    if variant=='weak': assert row['static']['approved'] and all(r['current_passed'] for r in row['comparisons'].values())


def test_measurement_errors_are_not_correct_rejections():
    row={'variant':'weak','status':'measurement_error','expected':False}
    recorded=summarize([row])['all']
    assert recorded['planned']==1 and recorded['measured']==0
    assert recorded['formal']['correct_reject']==0 and recorded['measurement_errors']==1
