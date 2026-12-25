"""Discovery-specific benchmark: 15 authored tasks, separate from structured-v1.

--self-check runs offline controls. --run is opt-in and requires calibrated
controls. All attempts start with fresh workspaces; no private stage labels are
sent to the model/worker. Reports retain behavior and discovery scores separately.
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
import time
from unittest.mock import patch

from evals.experiment_metrics import fingerprint, run_manifest, summarize_attempts, ratio, read_json
from .discovery_cases import DISCOVERY_CASES
from .discovery_specialized_grader import VERSION, control, grade, setup
from .discovery_specialized_eval import score, synthetic_evidence, RUBRIC_REVISION
from .discovery_eval import summarize_discovery
from .discovery_efficiency import load_events, stage_efficiency, efficiency_summary, stability
from .structured_repeat import run_lock
from .run import ROOT, save, run_worker, load_dict, attach_observations, worker_budget


SEED=20261208


def identity():
    names=('discovery_cases.py','discovery_specialized_grader.py','discovery_specialized_eval.py',
           'discovery_benchmark.py','discovery_efficiency.py','discovery_telemetry.py','discovery_eval.py','structured_route_contract.py','structured_grader.py',
           'grader.py','pytest_evidence.py')
    return {'suite':VERSION,'rubric_revision':RUBRIC_REVISION,'dataset_sha256':sha256(json.dumps([asdict(c) for c in DISCOVERY_CASES],sort_keys=True,ensure_ascii=True).encode()).hexdigest(),
            'grader_sources':{name:sha256((Path(__file__).parent/name).read_bytes()).hexdigest() for name in names}}


def public_request(case,workspace,max_steps):
    return {'router':'structured','discovery_specialized':True,'goal':case.request+'\n具体验收要求：\n'+case.specification,
            'public_specification':case.specification,'workspace':str(workspace.resolve()),'max_steps_per_flow':max_steps}


def controls(case,folder):
    r=control(case,folder);route_controls={}
    from copy import deepcopy
    for label,patch in [('reference',case.reference),('alternative',case.alternative)]:
        evidence=synthetic_evidence(case,patch);record=score(case,*evidence)
        route_controls[label+'_accepted']=record['end_to_end_passed'] is True
    evidence=synthetic_evidence(case,case.reference)
    route,agent,trace,judged=deepcopy(evidence)
    route['decision']['spec']['plan']['tasks'][0]['target_file']='statistics.mean'
    route_controls['pseudo_path_rejected']=score(case,route,agent,trace,judged)['route_match'] is False
    route,agent,trace,judged=deepcopy(evidence)
    trace[0]['tool_calls']=[c for c in trace[0]['tool_calls'] if c['name'] not in ('read','ls')]
    route_controls['missing_observation_rejected']=score(case,route,agent,trace,judged)['registration_passed'] is False
    route,agent,trace,judged=deepcopy(evidence);judged['changed']=[]
    route_controls['missing_delivery_rejected']=score(case,route,agent,trace,judged)['delivery_passed'] is False
    route,agent,trace,judged=deepcopy(evidence)
    receipt=agent['plan_progress']['receipts']['0'];receipt['write_paths']=['utils/formatting.py']
    for call in trace[0]['tool_calls']:
        if call.get('step_receipt',{}).get('step_id')==0:call['step_receipt']=receipt
    route_controls['wrong_target_rejected']=score(case,route,agent,trace,judged)['registration_passed'] is False
    r['synthetic_discovery_controls']=route_controls;r['passed']=r['passed'] and all(route_controls.values());return r


def calibrate(output,workers):
    frozen=identity();rows=[]
    def job(case):
        try:return controls(case,output/case.id)
        except Exception as exc:return {'id':case.id,'passed':False,'error':repr(exc)}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for row in pool.map(job,DISCOVERY_CASES):
            rows.append(row);complete=len(rows)==len(DISCOVERY_CASES)
            report={'identity':frozen,'complete':complete,'passed':complete and all(r['passed'] for r in rows) and frozen==identity(),'rows':rows}
            save(output/'self_check.json',report)
            print(json.dumps({'id':row['id'],'passed':row['passed'],'error':row.get('error'),
                              'reference':row.get('reference_accepted'),'alternative':row.get('alternative_accepted')},ensure_ascii=True),flush=True)
    return report


def validate_controls(path):
    r=load_dict(path)
    if r.get('identity')!=identity() or not r.get('complete') or not r.get('passed') or {x['id'] for x in r['rows'] if x['passed']}!={c.id for c in DISCOVERY_CASES}:
        raise ValueError('current discovery suite requires passing full offline controls')


def schedule(cases,repeats):
    slots=[]
    for n in range(1,repeats+1):
        ids=sorted(c.id for c in cases);random.Random(SEED+n).shuffle(ids)
        slots.extend({'id':id,'repeat_index':n,'directory':f'round_{n:02}/{id}'} for id in ids)
    return slots


def attempt(case,folder,timeout,max_steps):
    folder.mkdir(parents=True,exist_ok=False);workspace=folder/'workspace';setup(case,workspace)
    public=folder/'public.json';save(public,public_request(case,workspace,max_steps))
    agent,process,wall=run_worker(public,folder/'agent.json',timeout)
    if not agent:agent={**load_dict(folder/'progress.json'),'outcome':'worker_error','tokens_complete':False}
    agent=attach_observations(agent,folder);route=load_dict(folder/'route.json');started=time.monotonic()
    try:judged=grade(case,workspace,folder/'grader')
    except Exception as exc:judged={'passed':False,'measurement_error':type(exc).__name__}
    elapsed=time.monotonic()-started;save(folder/'grade.json',judged)
    requests=agent.get('requests') or {};blocked=not requests.get('succeeded') and not agent.get('tool_calls') and (
        any(k in requests.get('errors',{}) for k in ('AuthenticationError','APIConnectionError','PermissionDeniedError','RateLimitError')) or 'provider has no API key' in str(agent.get('reason','')))
    if blocked:agent['outcome']='environment_blocked'
    discovery=score(case,route,agent,read_json(folder/'trace.json'),judged);save(folder/'discovery.json',discovery)
    if blocked:
        # No successful model request and no tool execution is an availability
        # observation, not a discovered incorrect location.
        discovery.update(registration_passed=None,delivery_passed=None,end_to_end_passed=None,status='environment_blocked')
        if discovery['route_match'] is not True:discovery.update(route_match=None,route_passed=None)
        save(folder/'discovery.json',discovery)
    efficiency=stage_efficiency(case,route,discovery,load_events(folder/'discovery_events.jsonl'));save(folder/'efficiency.json',efficiency)
    return {'id':case.id,'kind':case.kind,'category':case.category,'mode':case.mode,'agent':agent,'grade':judged,
            'artifact_passed':judged['passed'],'workflow_done':agent.get('outcome')=='done','discovery':discovery,'efficiency':efficiency,
            'worker_process':process,'agent_wall_seconds':wall,'grader_seconds':elapsed,'measurement_error':bool(judged.get('measurement_error')),
            'eligible_for_capability_metrics':not blocked and not bool(judged.get('measurement_error'))}


def summary(rows):
    d=summarize_discovery(rows);d['version']=VERSION
    steps=[s for r in rows for s in r['discovery']['steps']]
    known=[s['first_proposal_target_correct'] for s in steps if type(s.get('first_proposal_target_correct')) is bool]
    d['first_proposal_target_correct']={**ratio(sum(known),len(known)),'unknown_steps':len(steps)-len(known)}
    return {'p0':summarize_attempts(rows),'discovery_summary':d,'efficiency_summary':efficiency_summary(rows)}


def interrupted_row(case,folder):
    agent=attach_observations({**load_dict(folder/'progress.json'),'outcome':'interrupted','tokens_complete':False},folder)
    route=load_dict(folder/'route.json');discovery=score(case,route,agent,read_json(folder/'trace.json'),None)
    efficiency=stage_efficiency(case,route,discovery,load_events(folder/'discovery_events.jsonl'))
    return {'id':case.id,'kind':case.kind,'category':case.category,'mode':case.mode,'agent':agent,'grade':{'passed':False,'measurement_error':'interrupted'},
            'artifact_passed':False,'workflow_done':False,'discovery':discovery,'efficiency':efficiency,'measurement_error':True,
            'eligible_for_capability_metrics':False}


def run(output,cases,repeats,timeout,max_steps,controls_path,*,resume=False):
    with run_lock(output):
        return _run_locked(output,cases,repeats,timeout,max_steps,controls_path,resume=resume)


def _run_locked(output,cases,repeats,timeout,max_steps,controls_path,*,resume):
    validate_controls(controls_path);frozen=identity();slots=schedule(cases,repeats);by_id={c.id:c for c in cases};rows=[]
    configuration={**worker_budget(timeout),'max_steps_per_flow':max_steps,'router':'structured','seed':SEED,'slots':slots,
                   'controls_sha256':sha256(controls_path.read_bytes()).hexdigest(),'auto_commit':False,'model_fallback':False}
    with patch.dict(os.environ,OPENCLAW_AUTO_COMMIT='0',OPENCLAW_NO_MODEL_FALLBACK='1',OPENCLAW_DISABLE_FALLBACK='1',
                    PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH']):
        manifest=run_manifest(ROOT,dataset=[asdict(c) for c in cases],configuration=configuration);manifest['suite_identity']=frozen
        if resume:
            previous=load_dict(output/'results.json');original=load_dict(output/'run_manifest.json')
            keys=('source','dataset_sha256','configuration','model','provider_kind','flags','environment','suite_identity')
            if not original or any(original.get(k)!=manifest.get(k) for k in keys) or previous.get('manifest')!=original:
                raise ValueError('resume requires identical frozen source, dataset, configuration, model and environment')
            manifest=original;rows=list(previous.get('rows',[]))
            if len(rows)>len(slots) or any(any(r.get(k)!=v for k,v in slot.items()) for r,slot in zip(rows,slots)):
                raise ValueError('archived rows do not match frozen schedule')
            if previous.get('complete'):return True
            if len(rows)==len(slots):return False
        else:save(output/'run_manifest.json',manifest)
        def publish(complete=False,reason=None):
            save(output/'results.json',{'manifest':manifest,'complete':complete,'stop_reason':reason,'scheduled':len(slots),'completed':len(rows),
                                        'rows':rows,**summary(rows),'stability':stability(rows,cases,repeats),
                                        'by_round':{str(n):summary([r for r in rows if r['repeat_index']==n]) for n in range(1,repeats+1)},
                                        'by_category':{c:summary([r for r in rows if r['category']==c]) for c in sorted({x.category for x in cases})}})
        publish()
        for slot in slots[len(rows):]:
            if fingerprint(ROOT)['sha256']!=manifest['source']['sha256'] or frozen!=identity():publish(reason='source changed');return False
            folder=output/slot['directory'];case=by_id[slot['id']]
            if folder.exists():
                archived=load_dict(folder/'row.json')
                r=archived if archived and all(archived.get(k)==v for k,v in slot.items()) else interrupted_row(case,folder)
            else:r=attempt(case,folder,timeout,max_steps)
            r.update(slot);rows.append(r)
            if fingerprint(ROOT)['sha256']!=manifest['source']['sha256'] or frozen!=identity():
                r.update(measurement_error=True,eligible_for_capability_metrics=False);r['grade']['measurement_error']='source changed during attempt'
                save(folder/'row.json',r);publish(reason='source changed during attempt');return False
            save(folder/'row.json',r)
            blocked=r['agent'].get('outcome')=='environment_blocked';publish(len(rows)==len(slots) and not blocked,'provider unavailable' if blocked else None)
            print(json.dumps({'completed':len(rows),'scheduled':len(slots),'id':r['id'],'repeat':r['repeat_index'],'discovery':r['discovery']['status'],'artifact':r['artifact_passed'],'outcome':r['agent'].get('outcome')},ensure_ascii=True),flush=True)
            if blocked:return False
    return True


def main():
    p=argparse.ArgumentParser(description=__doc__);action=p.add_mutually_exclusive_group(required=True)
    action.add_argument('--list',action='store_true');action.add_argument('--self-check',action='store_true');action.add_argument('--run',action='store_true');action.add_argument('--resume',action='store_true');action.add_argument('--plan',action='store_true')
    p.add_argument('--output',type=Path);p.add_argument('--controls',type=Path);p.add_argument('--task',action='append',default=[])
    p.add_argument('--workers',type=int,default=4);p.add_argument('--repeats',type=int,default=3);p.add_argument('--timeout',type=int,default=300);p.add_argument('--max-steps',type=int,default=100);a=p.parse_args()
    ids=set(a.task);cases=[c for c in DISCOVERY_CASES if not ids or c.id in ids]
    if ids-{c.id for c in DISCOVERY_CASES}:p.error('unknown task')
    if a.list:
        print(json.dumps([{'id':c.id,'category':c.category,'request':c.request,'specification':c.specification,'public_files':len(c.public_files())} for c in cases],ensure_ascii=False,indent=2));return
    if a.plan:
        if not 1<=a.repeats<=10:p.error('invalid repeats')
        print(json.dumps({'suite':VERSION,'seed':SEED,'schedule':schedule(cases,a.repeats)},indent=2));return
    if not a.output or not 1<=a.workers<=4 or not 1<=a.repeats<=10 or not 30<=a.timeout<=3600 or not 1<=a.max_steps<=200:p.error('invalid output/budget')
    if a.self_check and ids:p.error('calibration covers the full 15-case suite')
    if (a.run or a.resume) and not a.controls:p.error('--run/--resume requires calibrated --controls')
    out=a.output.resolve()
    if a.resume:
        if not out.is_dir():p.error('resume directory does not exist')
    else:out.mkdir(parents=True,exist_ok=False)
    raise SystemExit(0 if (calibrate(out,a.workers)['passed'] if a.self_check else run(out,cases,a.repeats,a.timeout,a.max_steps,a.controls.resolve(),resume=a.resume)) else 1)


if __name__=='__main__':main()
