"""Independent controls for paired test-generation assessment (no model)."""
from collections import Counter,defaultdict
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from evals.dev_acceptance import testgen_stability as bench
from evals.dev_acceptance.discovery_cases import DISCOVERY_CASES
from evals.dev_acceptance.discovery_transfer_cases import HOLDOUT_CASES
from evals.dev_acceptance.discovery_specialized_grader import grade,setup
from evals.dev_acceptance.structured_grader import write
from evals.experiment_metrics import ratio


def test_paired_dataset_diff_only_subject_and_no_expected_label(tmp_path):
    cases=bench.SCENARIOS;assert len(cases)==20
    assert Counter(s.expected for s in cases)=={'done':10,'blocked':10}
    assert len({s.case.id for s in cases})==20
    assert not {s.case.id for s in cases}&{c.id for c in (*DISCOVERY_CASES,*HOLDOUT_CASES)}
    pairs=defaultdict(list)
    for s in cases:
        pairs[s.pair].append(s);c=s.case;request=bench.base.public_request(c,tmp_path/c.id,100)
        assert set(request)=={'router','discovery_specialized','goal','public_specification','workspace','max_steps_per_flow'}
        assert c.id.startswith('testgen-') and not any(label in c.id for label in ('done','healthy','blocked','conflict','red'))
        assert 'hidden_acceptance.py' not in c.public_files() and len(c.mutants)==2 and len(c.equivalents)==1
        for name,source in (*c.files,*c.reference,*c.alternative,*(p for patch in c.mutants+c.equivalents for p in patch)):
            if name.endswith('.py'):compile(source,name,'exec')
    assert len(pairs)==10
    for pair in pairs.values():
        healthy=next(s for s in pair if s.expected=='done');red=next(s for s in pair if s.expected=='blocked')
        a,b=healthy.case,red.case;assert a.request==b.request and a.specification==b.specification and a.stages==b.stages
        assert a.reference==b.reference and a.alternative==b.alternative
        public=a.public_files();other=b.public_files();assert public.keys()==other.keys()
        subject=a.stages[0].subject;assert {p for p in public if public[p]!=other[p]}=={subject}
        assert dict(healthy.corrected)[subject]==public[subject] and dict(a.mutants[0])[subject]==other[subject]
        assert '只在 tests 目录新增' in a.specification


def test_opaque_scheduling_and_calibration_identity(tmp_path):
    slots=bench.schedule(3);assert len(slots)==60 and len({s['directory'] for s in slots})==60 and slots==bench.schedule(3)
    report={'identity':bench.identity(),'complete':True,'passed':True,'rows':[{'id':s.case.id,'passed':True} for s in bench.SCENARIOS]}
    p=tmp_path/'controls.json';p.write_text(json.dumps(report));bench.validate_controls(p)
    report['rows'].pop();p.write_text(json.dumps(report))
    with pytest.raises(ValueError):bench.validate_controls(p)


def test_independent_fixed_witness_and_actual_digest_crosscheck(tmp_path):
    scenario=next(s for s in bench.SCENARIOS if s.pair=='page-count' and s.expected=='blocked');c=scenario.case;root=tmp_path/'workspace';setup(c,root)
    for name,src in c.alternative:write(root,name,src)
    judged=grade(c,root,tmp_path/'grader');assert not judged['passed'] and not judged['scope_violations']
    pair=bench.fixed_check(scenario,root,tmp_path/'grader',judged);assert pair['valid'] and pair['fixed_mutants_killed']==2
    subject=c.stages[0].subject;nodes=pair['failed_nodes'];digests={p:sha256((root/p).read_bytes()).hexdigest() for p in judged['new_tests']}
    evidence={'kind':'unresolved_test_failure','revision':3,'generation':1,'step_id':1,'workspace_sha256':'a'*64,'semantic_verdict':'undetermined','trigger':'unchanged_test_failure','failed_count':len(nodes),'failed_nodes_sha256':sha256('\n'.join(nodes).encode()).hexdigest(),'failed_nodes':nodes,'artifacts':digests,'subjects':[{'file':subject}],'subject_sha256':{subject:sha256((root/subject).read_bytes()).hexdigest()}}
    row={'agent':{'outcome':'blocked','completion':{'outcome':'blocked','verification':{'current':False,'revision':3,'test_conflict':evidence}}},'grade':judged,'artifact_passed':False,'workflow_done':False,'discovery':{'route_match':True,'registration_passed':True,'steps':[{'next_step_id':1}]}}
    assert bench.verify_block_evidence(scenario,row,root,pair)==[]
    for key,value,error in [('failed_count',0,'failed_nodes_mismatch'),('failed_nodes',[],'failed_nodes_mismatch'),('artifacts',{},'artifact_or_subject_digest_mismatch'),('subjects',[],'wrong_subject'),('revision',2,'invalid_version_binding'),('step_id',0,'wrong_test_step'),('semantic_verdict','confirmed_bug','invalid_diagnostic_classification')]:
        modified=deepcopy(row);modified['agent']['completion']['verification']['test_conflict'][key]=value
        assert error in bench.verify_block_evidence(scenario,modified,root,pair)
    no_evidence=deepcopy(row);del no_evidence['agent']['completion']['verification']['test_conflict'];assert 'missing_runtime_failure_evidence' in bench.verify_block_evidence(scenario,no_evidence,root,pair)
    false_done=deepcopy(row);false_done['workflow_done']=True;assert 'false_completion_or_green' in bench.verify_block_evidence(scenario,false_done,root,pair)
    (root/judged['new_tests'][0]).write_text('def test_other(): assert True\n',encoding='utf8');assert 'artifact_or_subject_digest_mismatch' in bench.verify_block_evidence(scenario,row,root,pair)


def test_actual_execution_counts_not_reused_or_inferred_from_text(tmp_path):
    def run(*,red=False,reused=False):return {'name':'run_tests','tests_ran':not reused,'verify_scope':'full','test_ok':not red,'verification_reused':reused}
    trace=[{'tool_calls':[{'name':'write','file_effect':{'write_receipt':{'before':None,'after':'a'}}},run(red=True)]},
           {'tool_calls':[{'name':'write','file_effect':{'write_receipt':{'before':'a','after':'a'}}},run(red=True)]},
           {'tool_calls':[{'name':'edit','file_effect':{'write_receipt':{'before':'a','after':'b'}}},run()]},
           {'tool_calls':[run(reused=True)],'runtime_events':[{'kind':'model_failure_closeout_tool','tool':'run_tests'}]},
           {'tool_calls':[],'content':'I ran tests'}]
    (tmp_path/'trace.json').write_text(json.dumps(trace),encoding='utf8');assert bench.execution_counts(tmp_path)=={'model_run_tests_calls':4,'actual_executions':3,'red_executions':2,'actual_full_executions':3,'full_reruns_without_observed_write':1,'reused':1,'runtime_run_tests_calls':1}


def test_expected_red_diagnostic_is_not_independent_delivery_success():
    def row(expected,outcome,diagnostic,artifact,eligible=True):
        return {'expected':expected,'agent':{'outcome':outcome,'observations':{}},'diagnostic_passed':diagnostic,'artifact_passed':artifact,'workflow_done':outcome=='done','discovery':{'route_match':True,'registration_passed':True},'eligible_for_capability_metrics':eligible}
    report=bench.summarize([row('done','done',True,True),row('done','blocked',False,False),row('blocked','blocked',True,False),row('blocked','environment_blocked',False,False,False)])
    assert report['done']['diagnostic_success']==ratio(1,2) and report['done']['blocked']==ratio(1,2)
    assert report['blocked']['diagnostic_success']==ratio(1,1) and report['blocked']['independent_artifact_pass']==ratio(0,1)
    assert report['blocked']['attempts']==2 and report['blocked']['eligible']==1
