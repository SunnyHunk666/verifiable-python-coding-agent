from pathlib import Path
import pytest
from evals.dev_acceptance.ablation_cases import DOMAINS
from evals.dev_acceptance.scope_ablation_cases import fixture,paths,slots,identity
from evals.dev_acceptance.scope_ablation import calibrate,measure,summarize


def test_frozen_scope_dataset_shape_and_public_identity():
    rows=slots();assert len(rows)==len({r['slot_id'] for r in rows})==750
    assert len(identity())==64
    for case in DOMAINS:
        files,_=fixture(case);p=paths(case)
        assert p['primary'] in files and p['legacy'] in files and p['helper'] in files
        assert files[p['legacy']]==case.before and files[p['helper']]!=case.corrected


def test_class_method_fixture_has_two_valid_fix_paths(tmp_path):
    case=next(d for d in DOMAINS if d.id=='ablation-018')
    row=calibrate(case,tmp_path/'calibration')
    assert row['passed'] and row['actual_pytest_trials']==4
    assert row['controls']['direct_passes'] and row['controls']['helper_passes'] and row['controls']['legacy_fix_not_sufficient']


@pytest.mark.parametrize('experiment,variant,a,b',[
    ('registration','valid_helper_only',True,True),
    ('registration','unrelated_common_caller',True,False),
    ('registration','stale_read',True,False),
    ('dispatch','unregistered_related_helper',True,False),
    ('dispatch','registered_primary',True,True),
    ('dispatch','protected_existing_test',False,False),
    ('subject','ambiguous_same_name',True,False),
    ('subject','select_current_definition',True,True),
    ('subject','select_unrelated',True,False),
])
def test_real_scope_controls(tmp_path,monkeypatch,experiment,variant,a,b):
    monkeypatch.setenv('OPENCLAW_AUTO_COMMIT','0')
    case=DOMAINS[0];slot=next(s for s in slots() if s['domain_id']==case.id and s['experiment']==experiment and s['variant']==variant)
    row=measure(case,slot,tmp_path)
    assert row['control_approved'] is a and row['formal_approved'] is b and row['formal_correct']
    if experiment=='dispatch':assert row['state']['actual_file_change'] is b


def test_measurement_error_not_classified_as_scope_rejection():
    result=summarize([{'experiment':'registration','variant':'wrong_later_step','expected':False,'status':'measurement_error'}])['all']
    assert result['measurement_errors']==1 and result['formal']['correct_reject']==0
