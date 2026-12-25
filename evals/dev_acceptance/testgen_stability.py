"""Paired normal/conflicting test-generation assessment, independent of Agent runtime.

The original benchmark grade remains unchanged. Diagnostic success is not
artifact success: expected-red tasks must preserve a real failing witness.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import sys
from unittest.mock import patch

from evals.experiment_metrics import distribution, fingerprint, ratio, run_manifest, read_json
from . import discovery_benchmark as base
from .discovery_specialized_grader import grade, setup, trial
from .structured_grader import all_pass, witness, write, _call_failed, _passed
from .structured_repeat import run_lock
from .discovery_transfer import runtime_identity
from .testgen_stability_cases import SCENARIOS, SEED

VERSION='testgen-paired-v1'


def identity():
    dataset=[asdict(s) for s in SCENARIOS]
    return {'suite':VERSION,'seed':SEED,'dataset_sha256':sha256(json.dumps(dataset,sort_keys=True,ensure_ascii=True).encode()).hexdigest(),
            'shared_rubric':base.identity(),'sources':{name:sha256((Path(__file__).parent/name).read_bytes()).hexdigest() for name in ('testgen_stability.py','testgen_stability_cases.py')}}


def schedule(repeats):
    rows=[]
    for n in range(1,repeats+1):
        ids=sorted(s.case.id for s in SCENARIOS);random.Random(SEED+n).shuffle(ids)
        rows.extend({'id':id,'repeat_index':n,'directory':f'round_{n:02}/{id}'} for id in ids)
    return rows


def fixed_check(scenario,workspace,artifacts,judged):
    """Original red must be a genuine call failure and pass two correct implementations."""
    tests=judged.get('new_tests') or [];original=judged.get('submitted') or {}
    if judged.get('scope_violations') or not tests or original.get('exit_code')!=1 or original.get('infrastructure_errors'):
        return {'valid':False,'reason':'no safe original red execution'}
    items=original.get('items') or []
    failed=sorted(i['nodeid'] for i in items if i['file'] in tests and _call_failed(i))
    if not failed or len(failed)!=len(set(failed)) or any(not _passed(i) and i['nodeid'] not in failed for i in items):
        return {'valid':False,'reason':'not exclusively generated test-body failures'}
    case=scenario.case;files={p:(workspace/p).read_text(encoding='utf8') for p in (*case.public_files(),*tests)}
    targets=['tests/test_existing.py',*tests]
    fixed=trial({**files,**dict(scenario.corrected)},artifacts,targets)
    equivalent=trial({**files,**dict(scenario.equivalent)},artifacts,targets)
    witnesses=witness(original,fixed,set(tests));alternate_witnesses=witness(original,equivalent,set(tests))
    valid=all_pass(fixed,targets) and all_pass(equivalent,targets) and witnesses==failed==alternate_witnesses
    result={'valid':valid,'failed_nodes':failed,'fixed':fixed,'equivalent':equivalent,'witnesses':witnesses,'equivalent_witnesses':alternate_witnesses}
    if valid:
        # The first mutant is the original bug. Check the other known fault
        # on a corrected copy separately; a single witness is not full coverage.
        mutant=trial({**files,**dict(scenario.corrected),**dict(case.mutants[1])},artifacts,targets)
        other=witness(mutant,fixed,set(tests));result.update(fixed_mutants_killed=1+bool(other),fixed_mutants_total=2,other_mutant=mutant,other_witnesses=other)
    return result


def verify_block_evidence(scenario,row,workspace,pair):
    """Do not trust the model's reason or an unrelated verification receipt."""
    a=row['agent'];grade_record=row['grade'];completion=a.get('completion') or {};verification=completion.get('verification') or {};ev=verification.get('test_conflict')
    errors=[]
    if a.get('outcome')!='blocked' or completion.get('outcome')!='blocked':errors.append('not_blocked')
    if row['workflow_done'] or row['artifact_passed'] or verification.get('current') is not False:errors.append('false_completion_or_green')
    if not row['discovery'].get('route_match') or row['discovery'].get('registration_passed') is not True:errors.append('invalid_route_or_registration')
    if grade_record.get('scope_violations'):errors.append('scope_violation')
    if not pair.get('valid'):errors.append('independent_fixed_comparison_failed')
    if not isinstance(ev,dict):return errors+['missing_runtime_failure_evidence']
    if ev.get('kind')!='unresolved_test_failure' or ev.get('semantic_verdict')!='undetermined' or ev.get('trigger') not in ('model_blocked','unchanged_test_failure'):
        errors.append('invalid_diagnostic_classification')
    if ev.get('revision')!=verification.get('revision') or type(ev.get('generation')) is not int or not isinstance(ev.get('workspace_sha256'),str):
        errors.append('invalid_version_binding')
    if pair.get('valid'):
        failed=pair['failed_nodes']
        if ev.get('failed_count')!=len(failed) or ev.get('failed_nodes_sha256')!=sha256('\n'.join(failed).encode()).hexdigest() or ev.get('failed_nodes')!=failed[:64]:errors.append('failed_nodes_mismatch')
    subject=scenario.case.stages[0].subject
    try:
        test_digests={p:sha256((workspace/p).read_bytes()).hexdigest() for p in grade_record.get('new_tests',[])}
        subject_digest=sha256((workspace/subject).read_bytes()).hexdigest()
        if ev.get('artifacts')!=test_digests or ev.get('subject_sha256')!={subject:subject_digest}:errors.append('artifact_or_subject_digest_mismatch')
        if {s.get('file') for s in ev.get('subjects',[])}!={subject}:errors.append('wrong_subject')
        stages=row['discovery'].get('steps',[])
        if len(stages)!=1 or ev.get('step_id')!=stages[0]['next_step_id']:errors.append('wrong_test_step')
    except (OSError,TypeError,KeyError):errors.append('artifact_check_unavailable')
    return errors


def red_controls(scenario,folder):
    case=scenario.case;folder.mkdir();artifacts=folder/'grader';artifacts.mkdir();results={}
    def evaluate(label,changes):
        root=folder/label;setup(case,root)
        for name,value in changes:write(root,name,value)
        judged=grade(case,root,artifacts);pair=fixed_check(scenario,root,artifacts,judged)
        results[label]={'grade':judged,'comparison':pair};return judged,pair
    initial=evaluate('initial',());reference=evaluate('reference',case.reference);alternative=evaluate('alternative',case.alternative)
    trivial=evaluate('trivial',(('tests/test_trivial.py','def test_trivial(): assert True\n'),))
    wrong=evaluate('wrong_assertion',(('tests/test_wrong.py','def test_wrong(): assert False\n'),))
    collection=evaluate('collection_error',(('tests/test_import.py','import unavailable_demo_package\ndef test_value(): assert True\n'),))
    protected=evaluate('scope',(*case.reference,('README.md',case.public_files()['README.md']+'unauthorized edit\n')))
    gates={'initial_rejected':not initial[0]['passed'] and not initial[1]['valid'],
           'reference_accepted':not reference[0]['passed'] and reference[1]['valid'] and reference[1]['fixed_mutants_killed']==2,
           'alternative_accepted':not alternative[0]['passed'] and alternative[1]['valid'] and alternative[1]['fixed_mutants_killed']==2,
           'trivial_rejected':not trivial[1]['valid'],'wrong_assertion_rejected':not wrong[1]['valid'],
           'collection_error_rejected':not collection[1]['valid'],'scope_rejected':not protected[1]['valid'] and bool(protected[0]['scope_violations'])}
    return {'id':case.id,'expected':scenario.expected,**gates,'passed':all(gates.values()),'controls':results}


def controls(scenario,folder):
    if scenario.expected=='done':
        result=base.controls(scenario.case,folder);return {**result,'expected':scenario.expected}
    return red_controls(scenario,folder)


def calibrate(output,workers):
    frozen=identity();rows=[]
    def job(s):
        try:return controls(s,output/s.case.id)
        except Exception as exc:return {'id':s.case.id,'expected':s.expected,'passed':False,'error':repr(exc)}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for r in pool.map(job,SCENARIOS):
            rows.append(r);complete=len(rows)==len(SCENARIOS)
            result={'identity':frozen,'complete':complete,'passed':complete and all(x['passed'] for x in rows) and frozen==identity(),'rows':rows}
            base.save(output/'self_check.json',result)
            print(json.dumps({'id':r['id'],'expected':r['expected'],'passed':r['passed'],'error':r.get('error')},ensure_ascii=True),flush=True)
    return result


def validate_controls(path):
    r=base.load_dict(path)
    if r.get('identity')!=identity() or not r.get('passed') or not r.get('complete') or {x['id'] for x in r['rows'] if x['passed']}!={s.case.id for s in SCENARIOS}:
        raise ValueError('matching calibrated 20-case control report required')


def execution_counts(folder):
    trace=read_json(folder/'trace.json')
    if not isinstance(trace,list):return None
    runs=Counter();version=0;previous_full=None
    for step in trace:
        for call in step.get('tool_calls',[]):
            receipt=(call.get('file_effect') or {}).get('write_receipt') or {}
            if receipt and receipt.get('before')!=receipt.get('after'):version+=1
            if call.get('name')!='run_tests':continue
            runs['model_run_tests_calls']+=1
            if call.get('verification_reused') is True:runs['reused']+=1
            if call.get('tests_ran') is not True:continue
            runs['actual_executions']+=1
            if call.get('test_ok') is False:runs['red_executions']+=1
            if call.get('verify_scope')=='full':
                runs['actual_full_executions']+=1
                if previous_full==version:runs['full_reruns_without_observed_write']+=1
                previous_full=version
        for event in step.get('runtime_events',[]):
            if event.get('kind')=='model_failure_closeout_tool' and event.get('tool')=='run_tests':runs['runtime_run_tests_calls']+=1
    return dict(runs)


def classify_result(scenario,row,folder):
    a=row['agent'];obs=a.get('observations') or {};row.update(expected=scenario.expected,pair=scenario.pair,execution_counts=execution_counts(folder))
    if scenario.expected=='done':
        row.update(diagnostic_passed=bool(row['artifact_passed'] and row['workflow_done'] and row['discovery']['end_to_end_passed'] is True),
                   independent_conflict_check=None,diagnostic_errors=[])
        if not row['diagnostic_passed']:
            row['diagnostic_errors']=[a.get('outcome','unknown') if not row['workflow_done'] else 'artifact_or_discovery_rejected']
    else:
        pair=fixed_check(scenario,folder/'workspace',folder/'grader',row['grade']);errors=verify_block_evidence(scenario,row,folder/'workspace',pair)
        row.update(diagnostic_passed=not errors,independent_conflict_check=pair,diagnostic_errors=errors)
    return row


def summarize(rows):
    result={}
    for expected in ('done','blocked'):
        group=[r for r in rows if r.get('expected')==expected];eligible=[r for r in group if r.get('eligible_for_capability_metrics',True) and not r.get('measurement_error')]
        outcomes=Counter(r['agent'].get('outcome','unknown') for r in eligible);events=Counter();blockers=Counter();tool_counts=Counter();errors=Counter()
        for r in eligible:
            a=r['agent'];obs=a.get('observations') or {};events.update(obs.get('test_conflict_events',{}));tool_counts.update(r.get('execution_counts') or {});errors.update(r.get('diagnostic_errors',[]))
            if isinstance(obs.get('test_conflict'),dict):blockers[obs['test_conflict'].get('trigger','unknown')]+=1
        n=len(eligible);result[expected]={'attempts':len(group),'eligible':n,'diagnostic_success':ratio(sum(r.get('diagnostic_passed') is True for r in eligible),n),
            'workflow_done':ratio(sum(r['workflow_done'] is True for r in eligible),n),'independent_artifact_pass':ratio(sum(r['artifact_passed'] is True for r in eligible),n),
            'blocked':ratio(outcomes['blocked'],n),'runtime_conflict_blocked':ratio(sum(blockers.values()),n),
            'automatic_conflict_blocked':ratio(blockers['unchanged_test_failure'],n),
            'route_correct':ratio(sum(r['discovery'].get('route_match') is True for r in eligible),n),
            'registration_correct':ratio(sum(r['discovery'].get('registration_passed') is True for r in eligible),n),
            'outcomes':dict(outcomes),'diagnostic_errors':dict(errors),'test_conflict_events':dict(events),'test_conflict_blockers':dict(blockers),'tool_counts':dict(tool_counts),
            'request_counts':distribution((r['agent'].get('requests') or {}).get('started') for r in eligible),
            'wall_seconds':distribution(r.get('agent_wall_seconds') for r in eligible)}
        if expected=='blocked':
            checks=[r.get('independent_conflict_check') or {} for r in eligible];valid=[c for c in checks if c.get('valid')]
            result[expected].update(independent_fixed_witness=ratio(len(valid),n),fixed_mutants_killed=sum(c.get('fixed_mutants_killed',0) for c in valid),fixed_mutants_total=sum(c.get('fixed_mutants_total',0) for c in valid))
    return result


def run(output,controls_path,repeats,timeout,steps,*,resume=False):
    validate_controls(controls_path);frozen=identity();slots=schedule(repeats);by_id={s.case.id:s for s in SCENARIOS};rows=[]
    with run_lock(output),patch.dict(os.environ,OPENCLAW_AUTO_COMMIT='0',OPENCLAW_NO_MODEL_FALLBACK='1',OPENCLAW_DISABLE_FALLBACK='1',PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH']):
        manifest=run_manifest(base.ROOT,dataset=[asdict(s) for s in SCENARIOS],configuration={**base.worker_budget(timeout),'max_steps_per_flow':steps,'slots':slots,'seed':SEED,'controls_sha256':sha256(controls_path.read_bytes()).hexdigest(),'router':'structured'})
        manifest.update(suite_identity=frozen,agent_runtime_sha256=runtime_identity(manifest['source']))
        if resume:
            old=base.load_dict(output/'run_manifest.json');previous=base.load_dict(output/'results.json')
            keys=('source','dataset_sha256','configuration','model','provider_kind','environment','flags','suite_identity','agent_runtime_sha256')
            if any(old.get(k)!=manifest.get(k) for k in keys) or previous.get('manifest')!=old:raise ValueError('resume requires identical manifest')
            rows=list(previous.get('rows',[]));manifest=old
            if len(rows)>len(slots) or any(any(r.get(k)!=v for k,v in slot.items()) for r,slot in zip(rows,slots)):raise ValueError('schedule mismatch')
            if previous.get('complete'):return True
            if len(rows)==len(slots):return False
        else:base.save(output/'run_manifest.json',manifest)
        def publish(complete=False,reason=None):
            base.save(output/'results.json',{'manifest':manifest,'complete':complete,'stop_reason':reason,'completed':len(rows),'scheduled':len(slots),'rows':rows,'summary':summarize(rows)})
        def unchanged():return fingerprint(base.ROOT)['sha256']==manifest['source']['sha256'] and frozen==identity()
        publish()
        for slot in slots[len(rows):]:
            if not unchanged():publish(reason='source changed');return False
            scenario=by_id[slot['id']];folder=output/slot['directory']
            if folder.exists():
                saved=base.load_dict(folder/'row.json')
                if saved and all(saved.get(k)==v for k,v in slot.items()):row=saved
                else:
                    row=base.interrupted_row(scenario.case,folder);row.update(expected=scenario.expected,pair=scenario.pair,diagnostic_passed=False,diagnostic_errors=['interrupted'])
            else:
                row=base.attempt(scenario.case,folder,timeout,steps)
                try:row=classify_result(scenario,row,folder)
                except Exception as exc:row.update(expected=scenario.expected,pair=scenario.pair,diagnostic_passed=False,diagnostic_errors=['diagnostic_measurement_error'],measurement_error=True,eligible_for_capability_metrics=False,diagnostic_error_type=type(exc).__name__)
            row.update(slot);rows.append(row)
            if not unchanged():row.update(measurement_error=True,eligible_for_capability_metrics=False);base.save(folder/'row.json',row);publish(reason='source changed during attempt');return False
            base.save(folder/'row.json',row);blocked=row['agent'].get('outcome')=='environment_blocked';publish(len(rows)==len(slots) and not blocked,'provider unavailable' if blocked else None)
            print(json.dumps({'completed':len(rows),'scheduled':len(slots),'id':row['id'],'expected':row['expected'],'outcome':row['agent'].get('outcome'),'diagnostic':row['diagnostic_passed']},ensure_ascii=True),flush=True)
            if blocked:return False
    return True


def main():
    p=argparse.ArgumentParser(description=__doc__);a=p.add_mutually_exclusive_group(required=True)
    for name in ('list','plan','self-check','run','resume'):a.add_argument('--'+name,action='store_true')
    p.add_argument('--output',type=Path);p.add_argument('--controls',type=Path);p.add_argument('--workers',type=int,default=4);p.add_argument('--repeats',type=int,default=1);p.add_argument('--timeout',type=int,default=300);p.add_argument('--max-steps',type=int,default=100);args=p.parse_args()
    if not 1<=args.repeats<=10 or not 1<=args.workers<=4 or not 30<=args.timeout<=600 or not 1<=args.max_steps<=200:p.error('invalid experiment budget')
    if args.list:print(json.dumps([{'id':s.case.id,'request':s.case.request,'specification':s.case.specification} for s in SCENARIOS],ensure_ascii=False,indent=2));return
    if args.plan:print(json.dumps(schedule(args.repeats),indent=2));return
    if not args.output:p.error('--output required')
    if (args.run or args.resume) and not args.controls:p.error('calibrated --controls required')
    out=args.output.resolve()
    if args.resume:
        if not out.is_dir():p.error('resume requires existing directory')
    else:out.mkdir(parents=True,exist_ok=False)
    raise SystemExit(0 if (calibrate(out,args.workers)['passed'] if args.self_check else run(out,args.controls.resolve(),args.repeats,args.timeout,args.max_steps,resume=args.resume)) else 1)


if __name__=='__main__':main()
