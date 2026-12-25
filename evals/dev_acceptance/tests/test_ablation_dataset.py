"""Dataset integrity controls; not measurements of the Agent or its gates."""
from collections import Counter
import json

import pytest

from evals.dev_acceptance.ablation_cases import DOMAINS, GATE_STATES, PAIR_VARIANTS, FAULT_STATES
from evals.dev_acceptance.ablation_calibration import calibrate_domain, identity, manifest, schedule, validate_controls
from evals.dev_acceptance.structured_cases import SCENARIOS
from evals.dev_acceptance.discovery_cases import DISCOVERY_CASES
from evals.dev_acceptance.discovery_transfer_cases import HOLDOUT_CASES
from evals.dev_acceptance.testgen_stability_cases import SCENARIOS as TESTGEN


def test_new_domains_and_payload_boundary():
    ids = {c.id for c in DOMAINS}
    assert len(ids) == len(DOMAINS) == 30
    assert not ids.intersection(c.id for c in (*SCENARIOS, *DISCOVERY_CASES, *HOLDOUT_CASES, *(s.case for s in TESTGEN)))
    assert len({c.module for c in DOMAINS}) == len({c.specification for c in DOMAINS}) == 30
    assert Counter(c.kind for c in DOMAINS) == {'fix': 20, 'feature': 10}
    for c in DOMAINS:
        assert len({c.before, c.corrected, c.equivalent}) == 3
        assert len({c.existing, c.witness, c.alternate, c.hidden, c.weak}) == 5
        for source in (c.before, c.corrected, c.equivalent, c.existing, c.witness, c.alternate, c.hidden, c.weak):
            compile(source, '<ablation-fixture>', 'exec')
        for mode in ('implementation', 'compound', 'test_only', 'pathless_implementation'):
            files = c.public_files(mode=mode)
            assert files[c.module] == c.before
            assert c.specification in c.request(mode)
            assert 'hidden_acceptance.py' not in files and 'tests/test_submission.py' not in files
            for private in (c.corrected, c.equivalent, c.witness, c.alternate, c.hidden, c.weak):
                assert private not in files.values()
        healthy = c.public_files(healthy=True, mode='test_only')
        red = c.public_files(mode='test_only')
        assert healthy.keys() == red.keys() and {p for p in red if red[p] != healthy[p]} == {c.module}


def test_frozen_slots_are_not_independent_problem_count():
    rows = schedule()
    assert rows == schedule()
    assert len({r['slot_id'] for r in rows}) == len(rows)
    assert len({(r['experiment'], r['domain_id'], r['variant']) for r in rows}) == len(rows)
    assert manifest()['independent_domains'] == 30
    assert manifest()['slots_by_experiment'] == {'gate': 30*len(GATE_STATES),
                                                'paired_verification': 30*len(PAIR_VARIANTS),
                                                'model_failure': 30*len(FAULT_STATES)}
    assert all(len({r['domain_id'] for r in rows if r['experiment'] == group}) == 30
               for group in ('gate', 'paired_verification', 'model_failure'))


def test_calibration_checks_real_equivalent_exception_contract(tmp_path):
    c = next(c for c in DOMAINS if c.id == 'ablation-020')
    report = calibrate_domain(c, tmp_path/'control')
    assert report['passed'] and report['actual_pytest_trials'] == 6
    assert all(report['controls'].values())
    assert report['versions']['before']['exit_code'] == 1
    assert report['versions']['corrected']['exit_code'] == report['versions']['equivalent']['exit_code'] == 0
    assert report['witnesses']['tests/test_reference.py']['corrected']


def test_incomplete_or_stale_calibration_cannot_authorize_experiment(tmp_path):
    p = tmp_path/'self_check.json'
    p.write_text(json.dumps({'identity': identity(), 'complete': False, 'passed': False, 'rows': []}), encoding='utf8')
    with pytest.raises(ValueError):
        validate_controls(p)
    p.write_text(json.dumps({'identity': {}, 'complete': True, 'passed': True,
                             'rows': [{'id': c.id, 'passed': True} for c in DOMAINS]}), encoding='utf8')
    with pytest.raises(ValueError):
        validate_controls(p)
