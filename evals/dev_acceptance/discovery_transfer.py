"""Frozen transfer evaluation using the same independent Discovery rubric.

No original benchmark source is modified. The runner passes only public data to
its existing worker; all private labels/controls are controller-side.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

from evals.experiment_metrics import fingerprint, run_manifest
from . import discovery_benchmark as base
from .discovery_transfer_cases import HOLDOUT_CASES
from .discovery_specialized_grader import grade, setup, test_path
from .structured_grader import write
from .structured_repeat import run_lock

VERSION='discovery-transfer-v1'
SEED=20261209
# Two creation tasks use different public APIs, so their negative control must
# implement those APIs incorrectly rather than rely on the old normalizer.
NEW_MODULE_NEGATIVES={
    'transfer-feature-converter-module': (('converters/units.py','def minutes_to_seconds(minutes): return minutes\ndef seconds_to_minutes(seconds): return seconds\n'),),
    'transfer-compound-two-new-modules': (('encoding_rules/binary.py','def encode_number(number): return str(number)\n'),('display_rules/decimal.py','def display_number(number): return str(number)\n')),
}


def runtime_identity(source):
    files={k:v for k,v in source['files'].items() if not k.startswith('evals/')}
    return sha256(json.dumps(files,sort_keys=True).encode()).hexdigest()


def identity():
    return {'suite':VERSION,'seed':SEED,'dataset_sha256':sha256(json.dumps([asdict(c) for c in HOLDOUT_CASES],sort_keys=True,ensure_ascii=True).encode()).hexdigest(),
            'shared_rubric':base.identity(),
            'sources':{name:sha256((Path(__file__).parent/name).read_bytes()).hexdigest() for name in ('discovery_transfer_cases.py','discovery_transfer.py')}}


def schedule(cases,repeats):
    # A distinct fixed schedule, no reuse of baseline task IDs or workspaces.
    import random
    slots=[]
    for n in range(1,repeats+1):
        ids=sorted(c.id for c in cases);random.Random(SEED+n).shuffle(ids)
        slots.extend({'id':id,'repeat_index':n,'directory':f'round_{n:02}/{id}'} for id in ids)
    return slots


def creation_behavior_controls(case,folder):
    """Use semantic negative solutions with real APIs and valid artifact paths."""
    folder.mkdir(parents=True,exist_ok=False);artifacts=folder/'grader';artifacts.mkdir()
    baseline=case.public_files();results={}
    def evaluate(label,changes):
        root=folder/label;setup(case,root)
        for name,content in changes:write(root,name,content)
        results[label]=grade(case,root,artifacts);return results[label]
    initial=evaluate('initial',());reference=evaluate('reference',case.reference);alternative=evaluate('alternative',case.alternative)
    wrong=evaluate('wrong_behavior',NEW_MODULE_NEGATIVES[case.id]);scope=evaluate('scope',(*case.reference,('README.md',baseline['README.md']+'\nunauthorized edit\n')))
    partial=evaluate('partial',case.reference[:-1]) if len(case.stages)>1 else None
    duplicate=evaluate('duplicate_module',(*case.reference,(case.stages[0].new_root+'/extra_module.py','def extra(): return 0\n')))
    submitted=wrong.get('submitted',{})
    gates={'initial_rejected':not initial['passed'],'reference_accepted':reference['passed'],'alternative_accepted':alternative['passed'],
           'wrong_behavior_rejected':not wrong['passed'] and not wrong['scope_violations'] and wrong['reason']=='behavior rejected' and bool(submitted.get('assertion_failures')) and not submitted.get('infrastructure_errors'),
           'scope_rejected':not scope['passed'] and bool(scope['scope_violations']),
           'partial_rejected':None if partial is None else not partial['passed'],
           'duplicate_module_rejected':not duplicate['passed'] and bool(duplicate['scope_violations'])}
    return {'id':case.id,'category':case.category,**gates,'passed':all(v for v in gates.values() if v is not None),'controls':results}


def controls(case,folder):
    # Retain the original scorer and synthetic positive/negative controls.
    if case.id not in NEW_MODULE_NEGATIVES:return base.controls(case,folder)
    r=creation_behavior_controls(case,folder)
    from copy import deepcopy
    from .discovery_specialized_eval import score,synthetic_evidence
    route_controls={}
    for label,solution in [('reference',case.reference),('alternative',case.alternative)]:
        route_controls[label+'_accepted']=score(case,*synthetic_evidence(case,solution))['end_to_end_passed'] is True
    evidence=synthetic_evidence(case,case.reference)
    route,agent,trace,judged=deepcopy(evidence);trace[0]['tool_calls']=[c for c in trace[0]['tool_calls'] if c['name']!='ls']
    route_controls['missing_observation_rejected']=score(case,route,agent,trace,judged)['registration_passed'] is False
    route,agent,trace,judged=deepcopy(evidence);judged['changed']=[]
    route_controls['missing_delivery_rejected']=score(case,route,agent,trace,judged)['delivery_passed'] is False
    route,agent,trace,judged=deepcopy(evidence);receipt=agent['plan_progress']['receipts']['0'];receipt['write_paths']=['utils/incorrect.py']
    for c in trace[0]['tool_calls']:
        if c.get('step_receipt',{}).get('step_id')==0:c['step_receipt']=receipt
    route_controls['wrong_target_rejected']=score(case,route,agent,trace,judged)['registration_passed'] is False
    route,agent,trace,judged=deepcopy(evidence);route['decision']['spec']['plan']['tasks'][0]['target_file']='statistics.mean'
    route_controls['pseudo_path_rejected']=score(case,route,agent,trace,judged)['route_match'] is False
    r['synthetic_discovery_controls']=route_controls;r['passed']=r['passed'] and all(route_controls.values());return r


def calibrate(output,workers):
    frozen=identity();rows=[]
    def job(case):
        try:return controls(case,output/case.id)
        except Exception as exc:return {'id':case.id,'passed':False,'error':repr(exc)}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for row in pool.map(job,HOLDOUT_CASES):
            rows.append(row);complete=len(rows)==len(HOLDOUT_CASES)
            report={'identity':frozen,'complete':complete,'passed':complete and all(r['passed'] for r in rows) and frozen==identity(),'rows':rows}
            base.save(output/'self_check.json',report)
            print(json.dumps({'id':row['id'],'passed':row['passed'],'error':row.get('error')},ensure_ascii=True),flush=True)
    return report


def validate_controls(path):
    r=base.load_dict(path)
    if r.get('identity')!=identity() or not r.get('complete') or not r.get('passed') or {x['id'] for x in r['rows'] if x['passed']}!={c.id for c in HOLDOUT_CASES}:
        raise ValueError('transfer suite requires its own passing complete offline controls')


def run(output,cases,repeats,timeout,max_steps,controls_path,*,resume=False):
    with run_lock(output):
        validate_controls(controls_path);frozen=identity();slots=schedule(cases,repeats);by_id={c.id:c for c in cases};rows=[]
        conf={**base.worker_budget(timeout),'max_steps_per_flow':max_steps,'router':'structured','seed':SEED,'slots':slots,
              'controls_sha256':sha256(controls_path.read_bytes()).hexdigest(),'auto_commit':False,'model_fallback':False}
        with patch.dict(os.environ,OPENCLAW_AUTO_COMMIT='0',OPENCLAW_NO_MODEL_FALLBACK='1',OPENCLAW_DISABLE_FALLBACK='1',PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH']):
            manifest=run_manifest(base.ROOT,dataset=[asdict(c) for c in cases],configuration=conf);manifest['suite_identity']=frozen
            manifest['agent_runtime_sha256']=runtime_identity(manifest['source'])
            if resume:
                previous=base.load_dict(output/'results.json');original=base.load_dict(output/'run_manifest.json')
                keys=('source','dataset_sha256','configuration','model','provider_kind','flags','environment','suite_identity','agent_runtime_sha256')
                if not original or any(original.get(k)!=manifest.get(k) for k in keys) or previous.get('manifest')!=original:
                    raise ValueError('resume requires identical frozen source, data, controls, model and environment')
                manifest=original;rows=list(previous.get('rows',[]))
                if len(rows)>len(slots) or any(any(r.get(k)!=v for k,v in s.items()) for r,s in zip(rows,slots)):
                    raise ValueError('archived rows do not match frozen schedule')
                if previous.get('complete'):return True
                if len(rows)==len(slots):return False
            else:base.save(output/'run_manifest.json',manifest)
            def publish(complete=False,reason=None):
                base.save(output/'results.json',{'manifest':manifest,'complete':complete,'stop_reason':reason,'scheduled':len(slots),'completed':len(rows),'rows':rows,
                    **base.summary(rows),'stability':base.stability(rows,cases,repeats),
                    'by_round':{str(n):base.summary([r for r in rows if r['repeat_index']==n]) for n in range(1,repeats+1)},
                    'by_category':{c:base.summary([r for r in rows if r['category']==c]) for c in sorted({x.category for x in cases})}})
            def unchanged():return fingerprint(base.ROOT)['sha256']==manifest['source']['sha256'] and frozen==identity()
            publish()
            for slot in slots[len(rows):]:
                if not unchanged():publish(reason='source changed');return False
                folder=output/slot['directory'];case=by_id[slot['id']]
                if folder.exists():
                    old=base.load_dict(folder/'row.json');row=old if old and all(old.get(k)==v for k,v in slot.items()) else base.interrupted_row(case,folder)
                else:row=base.attempt(case,folder,timeout,max_steps)
                row.update(slot);rows.append(row)
                if not unchanged():
                    row.update(measurement_error=True,eligible_for_capability_metrics=False);row['grade']['measurement_error']='source changed during attempt'
                    base.save(folder/'row.json',row);publish(reason='source changed during attempt');return False
                base.save(folder/'row.json',row)
                blocked=row['agent'].get('outcome')=='environment_blocked';publish(len(rows)==len(slots) and not blocked,'provider unavailable' if blocked else None)
                print(json.dumps({'completed':len(rows),'scheduled':len(slots),'id':row['id'],'repeat':row['repeat_index'],'discovery':row['discovery']['status'],'artifact':row['artifact_passed'],'outcome':row['agent'].get('outcome')},ensure_ascii=True),flush=True)
                if blocked:return False
    return True


def main():
    p=argparse.ArgumentParser(description=__doc__);action=p.add_mutually_exclusive_group(required=True)
    for name in ('list','plan','self-check','run','resume'):action.add_argument('--'+name,action='store_true')
    p.add_argument('--output',type=Path);p.add_argument('--controls',type=Path);p.add_argument('--task',action='append',default=[])
    p.add_argument('--workers',type=int,default=4);p.add_argument('--repeats',type=int,default=1);p.add_argument('--timeout',type=int,default=300);p.add_argument('--max-steps',type=int,default=100);a=p.parse_args()
    ids=set(a.task);cases=[c for c in HOLDOUT_CASES if not ids or c.id in ids]
    if ids-{c.id for c in HOLDOUT_CASES}:p.error('unknown task')
    if a.list:
        print(json.dumps([{'id':c.id,'category':c.category,'request':c.request,'specification':c.specification} for c in cases],ensure_ascii=False,indent=2));return
    if a.plan:
        if not 1<=a.repeats<=10:p.error('invalid repeats')
        print(json.dumps({'suite':VERSION,'seed':SEED,'schedule':schedule(cases,a.repeats)},indent=2));return
    if not a.output or not 1<=a.workers<=4 or not 1<=a.repeats<=10 or not 30<=a.timeout<=3600 or not 1<=a.max_steps<=200:p.error('invalid output/budget')
    if a.self_check and ids:p.error('calibration requires the full transfer suite')
    if (a.run or a.resume) and not a.controls:p.error('--run/--resume requires --controls')
    out=a.output.resolve()
    if a.resume:
        if not out.is_dir():p.error('resume requires existing output')
    else:out.mkdir(parents=True,exist_ok=False)
    raise SystemExit(0 if (calibrate(out,a.workers)['passed'] if a.self_check else run(out,cases,a.repeats,a.timeout,a.max_steps,a.controls.resolve(),resume=a.resume)) else 1)


if __name__=='__main__':main()
