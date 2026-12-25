from collections import Counter
from types import SimpleNamespace as NS
from evals.dev_acceptance.structured_cases import SCENARIOS, SMOKE_IDS
from evals.dev_acceptance.structured_benchmark import public_request, full_request
from evals.dev_acceptance.structured_grader import public_files, setup, oracle, grade
from evals.dev_acceptance.structured_route_contract import route_matches


def find(id):
    return next(s for s in SCENARIOS if s.id == id)


def test_balanced_distinct_suite_and_public_private_boundary(tmp_path):
    assert len({s.id for s in SCENARIOS}) == 30
    assert Counter(s.kind for s in SCENARIOS) == {'fix':10,'feature':10,'test_generation':10}
    assert Counter(s.mode for s in SCENARIOS) == {'implementation':10,'compound':10,'test_generation':10}
    assert set(SMOKE_IDS) <= {s.id for s in SCENARIOS}
    for s in SCENARIOS:
        exposed = public_request(s, tmp_path, 80)
        assert set(exposed) == {'router','goal','workspace','public_specification','benchmark_route_contract','max_steps_per_flow'}
        assert 'hidden_acceptance.py' not in public_files(s)
        assert exposed['goal'] == full_request(s) and s.case.specification in exposed['goal'] and exposed['router'] == 'structured'
        assert all(name in public_files(s) for name in s.implementations)


def step(flow, target='', subject=None, related=()):
    return NS(workflow=flow,target_file=target,mutating=flow in ('bugfix','feature','test_generation'),
              test_subjects=() if subject is None else (NS(file=subject,related_steps=related),))


def spec(tasks,writes,reads=()):
    for i,t in enumerate(tasks):
        if not hasattr(t,'depends_on'):t.depends_on=(i-1,) if i else ()
    return NS(plan=NS(tasks=tasks),write_scope=writes,read_scope=reads,acceptance='tests')


def test_route_rubric_rejects_wrong_subject_and_scope_and_accepts_readonly_steps():
    c = find('structured-fix-pagination').route_contract()
    tasks = [step('bugfix','pages.py'),step('test_generation','tests/test_submission.py','pages.py',(0,)),step('verification')]
    assert route_matches(spec(tasks,c['writes']),c)
    assert not route_matches(spec(tasks,[*c['writes'],'README.md']),c)
    wrong = [tasks[0],step('test_generation','tests/test_submission.py','elsewhere.py',(0,)),tasks[2]]
    assert not route_matches(spec(wrong,c['writes']),c)
    assert not route_matches(spec(tasks[:-1],c['writes']),c)
    discovery = find('structured-fix-csv-discovery').route_contract()
    assert route_matches(spec([step('discovery'),step('bugfix'),step('verification')],[]),discovery)
    assert not route_matches(spec([step('bugfix'),step('verification')],[]),discovery)


def test_compound_grade_rejects_trivial_and_partial_changes(tmp_path):
    c = find('structured-fix-two-files')
    root=tmp_path/'workspace'; setup(c,root); oracle(c,root)
    assert grade(c,root,tmp_path/'grader')['passed']
    (root/'tests/test_labels.py').write_text('def test_trivial(): assert True\n',encoding='utf-8')
    r=grade(c,root,tmp_path/'grader')
    assert not r['passed'] and r['pairs'][0]['witnesses'] and not r['pairs'][1]['witnesses']
    (root/'labels.py').write_text(dict(c.extra_files)['labels.py'],encoding='utf-8')
    assert not grade(c,root,tmp_path/'grader')['passed']


def test_correct_artifact_grade_does_not_require_agent_receipt(tmp_path):
    c=find('fix-empty-mean');root=tmp_path/'workspace';setup(c,root);oracle(c,root)
    assert grade(c,root,tmp_path/'grader')['passed']
    (root/'tests/test_extra.py').write_text('def test_trivial(): assert True\n',encoding='utf-8')
    assert not grade(c,root,tmp_path/'grader')['passed']
