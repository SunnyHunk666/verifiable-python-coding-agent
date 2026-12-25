"""Prespecified, independently reset repeated-task experiment for structured-v1.

No model calls with --plan. --run requires passing controls. --resume continues
only an identical frozen experiment; interrupted slots are recorded as unknown,
never silently discarded or rerun as if no costs were incurred.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import sys
from unittest.mock import patch

from evals.experiment_metrics import fingerprint, run_manifest, ratio, read_json
from .discovery_eval import score_discovery
from .run import ROOT, save, load_dict, attach_observations, worker_budget
from .structured_cases import SCENARIOS
from .structured_benchmark import (VERSION, REQUEST_VERSION, identity, full_request, validate_controls,
                                   attempt, report_rows)

SEED = 20261208
REPEATS = 3
# Prespecified strata (7 fixes, 7 features, 6 test-only; 7 pure, 7 compound).
QUOTAS = {('fix', 'implementation'): 3, ('fix', 'compound'): 4,
          ('feature', 'implementation'): 4, ('feature', 'compound'): 3,
          ('test_generation', 'test_generation'): 6}
# Deliberately include prior routing/recovery edge cases and multi-file tasks.
# This is a challenge-enriched stratified subset, not a random population sample.
MANDATORY = {
    'structured-fix-csv-discovery': 'pathless implementation discovery and prior step rejections',
    'structured-fix-dedupe': 'prior verification-before-receipt rejection',
    'structured-fix-two-files': 'compound two-file repair and two test subjects',
    'structured-feature-two-requirements': 'previous same-file symbol-scope defect',
    'structured-feature-reference': 'multiple read-only reference files',
    'structured-feature-two-files': 'compound two-file feature and two test subjects',
    'transfer-tests-field-selection': 'pathless test discovery and prior step rejections',
    'transfer-tests-csv-escaping': 'previous coordinated-symbol binding defect',
}


def select(scenarios=SCENARIOS, seed=SEED):
    rng = random.Random(seed)
    selected = []
    for (kind, mode), count in QUOTAS.items():
        group = sorted((s for s in scenarios if (s.kind, s.mode) == (kind, mode)), key=lambda s: s.id)
        must = [s for s in group if s.id in MANDATORY]
        rest = [s for s in group if s.id not in MANDATORY]
        if len(must) > count or len(group) < count:
            raise ValueError('sampling quota cannot be satisfied')
        selected.extend(must + rng.sample(rest, count-len(must)))
    selected.sort(key=lambda s: s.id)
    if len({s.id for s in selected}) != 20 or set(MANDATORY) - {s.id for s in selected}:
        raise ValueError('invalid stability sample')
    return selected


def schedule(selected, repeats=REPEATS, seed=SEED):
    if type(repeats) is not int or not 2 <= repeats <= 10:
        raise ValueError('repeats must be 2..10')
    result = []
    for index in range(1,repeats+1):
        ids = sorted(s.id for s in selected)
        random.Random(seed + index).shuffle(ids)
        for id in ids:
            result.append({'id': id, 'repeat_index': index, 'attempt_id': f'r{index:02}_{id}',
                           'directory': f'round_{index:02}/{id}'})
    return result


def sample_plan(selected, repeats=REPEATS):
    return {'experiment': 'structured_repeat_stability', 'suite': VERSION, 'request_version': REQUEST_VERSION,
            'seed': SEED, 'repeats': repeats, 'sampling': 'challenge-enriched stratified seeded sample',
            'strata': [{'kind': k, 'mode': m, 'count': n} for (k,m),n in QUOTAS.items()],
            'selected': [{'id': s.id, 'kind': s.kind, 'mode': s.mode, 'selection_reason': MANDATORY.get(s.id,'seeded stratum draw')} for s in selected],
            'scheduled_attempts': len(selected)*repeats, 'schedule': schedule(selected,repeats)}


def eligible(row):
    return (row.get('eligible_for_capability_metrics') is True and not row.get('measurement_error')
            and not row.get('grade',{}).get('measurement_error') and row.get('agent',{}).get('outcome') != 'environment_blocked')


def joint(row):
    return row.get('artifact_passed') is True and row.get('workflow_done') is True


def classify(values, expected):
    if len(values) != expected or any(v is None for v in values): return 'unknown'
    if all(values): return 'stable_success'
    if not any(values): return 'stable_failure'
    return 'mixed'


def stability_summary(rows, selected, repeats):
    expected = {(s.id, i) for s in selected for i in range(1,repeats+1)}
    observed = {(r['id'],r['repeat_index']):r for r in rows}
    if len(observed) != len(rows) or set(observed) - expected:
        raise ValueError('duplicate or unscheduled attempt')
    per_task = []
    for s in selected:
        runs=[]
        for i in range(1,repeats+1):
            r=observed.get((s.id,i))
            if r is None:
                runs.append({'repeat_index':i,'status':'not_run','joint_success':None,'route_match':None})
                continue
            valid=eligible(r)
            route=r.get('route',{}).get('matches')
            runs.append({'repeat_index':i,'status':'evaluated' if valid else 'ineligible',
                         'joint_success':joint(r) if valid else None,
                         'route_match':route if valid and type(route) is bool else None,
                         'artifact_passed':r.get('artifact_passed') if valid else None,
                         'workflow_done':r.get('workflow_done') if valid else None,
                         'outcome':r.get('agent',{}).get('outcome'),
                         'route_reason':r.get('route',{}).get('decision_reason'),
                         'agent_wall_seconds':r.get('agent_wall_seconds'),
                         'attempt_id':r.get('attempt_id')})
        values=[r['joint_success'] for r in runs];routes=[r['route_match'] for r in runs]
        observed_values=[v for v in values if v is not None]
        per_task.append({'id':s.id,'kind':s.kind,'mode':s.mode,'runs':runs,
                         'joint_class':classify(values,repeats),'route_class':classify(routes,repeats),
                         'success_frequency':ratio(sum(observed_values),len(observed_values))})

    def group(tasks, key):
        counts=Counter(t[key] for t in tasks)
        known=len(tasks)-counts['unknown']
        return {'tasks':len(tasks), 'classifiable':known,
                'stable_success':counts['stable_success'],'mixed':counts['mixed'],'stable_failure':counts['stable_failure'],'unknown':counts['unknown'],
                'stable_success_rate':ratio(counts['stable_success'],known),
                'mixed_rate':ratio(counts['mixed'],known),'stable_failure_rate':ratio(counts['stable_failure'],known),
                'stable_success_over_all_selected':ratio(counts['stable_success'],len(tasks))}

    evaluated=[r for r in rows if eligible(r)]
    return {'scheduled_attempts':len(expected),'completed_attempts':len(rows),'eligible_attempts':len(evaluated),
            'ineligible_attempts':len(rows)-len(evaluated),'not_run_attempts':len(expected)-len(rows),
            'joint_success_rate':ratio(sum(joint(r) for r in evaluated),len(evaluated)),
            'joint_success_over_all_attempted':ratio(sum(joint(r) for r in evaluated),len(rows)),
            'joint_stability':group(per_task,'joint_class'),'route_stability':group(per_task,'route_class'),
            'by_kind':{k:group([t for t in per_task if t['kind']==k],'joint_class') for k in sorted({s.kind for s in selected})},
            'by_mode':{k:group([t for t in per_task if t['mode']==k],'joint_class') for k in sorted({s.mode for s in selected})},
            'per_task':per_task}


def result_report(manifest, rows, selected, repeats, stop_reason=None):
    plan=manifest['repeat_plan']; expected=plan['schedule']
    for r,slot in zip(rows,expected):
        if (r['id'],r['repeat_index'],r['attempt_id']) != (slot['id'],slot['repeat_index'],slot['attempt_id']):
            raise ValueError('attempt order differs from frozen schedule')
    if len(rows)>len(expected): raise ValueError('too many attempts')
    return {'manifest':manifest,'complete':len(rows)==len(expected) and stop_reason is None,
            'stop_reason':stop_reason,'rows':rows,
            'stability':stability_summary(rows,selected,repeats),
            **report_rows(rows),
            'by_round':{str(i):report_rows([r for r in rows if r['repeat_index']==i]) for i in range(1,repeats+1)},
            'limits':['Authored module-level tasks, not representative of all software repositories.',
                      'Challenge-enriched selection; do not equate this subset with the full 30 tasks.',
                      'Repeated attempts of one task are correlated; report empirical stability, not independent-sample confidence.',
                      'Unknown/ineligible attempts never count as stable success or stable failure.']}


def interrupted_row(s, folder):
    # An incomplete directory may contain a real request or useful partial
    # trace; do not erase it and do not retry the slot invisibly.
    a={**load_dict(folder/'progress.json'),'settings':load_dict(folder/'settings.json'),
       'outcome':'interrupted','reason':'previous run ended before publishing a validated row','tokens_complete':False}
    a=attach_observations(a,folder)
    route=load_dict(folder/'route.json');check=load_dict(folder/'route_check.json')
    discovery=score_discovery(s,route,a,read_json(folder/'trace.json'),None)
    return {'id':s.id,'kind':s.kind,'mode':s.mode,'pathless':s.pathless,'multi_action':s.multi_action,
            'agent':a,'agent_wall_seconds':None,'grader_seconds':None,'grade':{'passed':False,'measurement_error':'interrupted'},
            'artifact_passed':False,'workflow_done':False,'measurement_error':True,'eligible_for_capability_metrics':False,'discovery':discovery,
            'route':{'observed':route.get('decision',{}).get('kind'),'source':route.get('source'),
                     'reason':route.get('reason'),'decision_reason':route.get('decision',{}).get('reason'),
                     'matches':discovery['route_match'],'worker_matches':check.get('execution_gate_matches',check.get('matches')),'handoff_contract_equal':False}}


@contextmanager
def run_lock(output):
    """OS lock is released even after a crashed controller; no stale-PID guess."""
    with (output/'.run.lock').open('a+b') as stream:
        if stream.tell()==0:
            stream.write(b'0');stream.flush()
        stream.seek(0)
        if os.name=='nt':
            import msvcrt
            try: msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
            except OSError as exc: raise RuntimeError('another controller owns this experiment') from exc
        else:
            import fcntl
            try: fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            except OSError as exc: raise RuntimeError('another controller owns this experiment') from exc
        try: yield
        finally:
            stream.seek(0)
            if os.name=='nt': msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
            else: fcntl.flock(stream.fileno(),fcntl.LOCK_UN)


def run(output, controls, timeout, max_steps, repeats=REPEATS, *, resume=False):
    if resume:
        if not output.is_dir(): raise ValueError('resume directory does not exist')
    else:
        output.mkdir(parents=True,exist_ok=False)
    with run_lock(output):
        return _run_locked(output, controls, timeout, max_steps, repeats, resume=resume)


def _run_locked(output, controls, timeout, max_steps, repeats, *, resume):
    selected=select();by_id={s.id:s for s in selected};plan=sample_plan(selected,repeats)
    validate_controls(controls,selected)
    configuration={**worker_budget(timeout),'max_steps_per_flow':max_steps,'max_iterations':8,
                   'router':'structured','auto_commit':False,'model_fallback':False,'request_version':REQUEST_VERSION,
                   'controls_sha256':sha256(controls.read_bytes()).hexdigest(),'repeat_plan':plan}
    with patch.dict(os.environ,OPENCLAW_AUTO_COMMIT='0',OPENCLAW_NO_MODEL_FALLBACK='1',OPENCLAW_DISABLE_FALLBACK='1',
                    PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH']):
        manifest=run_manifest(ROOT,dataset=[{'scenario':asdict(s),'request':full_request(s)} for s in selected],configuration=configuration)
        manifest['repeat_plan']=plan;manifest['suite_identity']=identity()
        result_path=output/'results.json';manifest_path=output/'run_manifest.json'
        if resume:
            frozen=load_dict(manifest_path); previous=load_dict(result_path)
            # Git dirty state can change because reports are written; source
            # fingerprint, dataset, environment, model, flags and schedule must not.
            keys=('source','dataset_sha256','configuration','model','provider_kind','flags','environment','suite_identity','repeat_plan')
            if any(frozen.get(k)!=manifest.get(k) for k in keys) or previous.get('manifest')!=frozen:
                raise ValueError('resume requires identical frozen source, dataset, config, model and schedule')
            manifest=frozen;rows=list(previous.get('rows',[]));result_report(manifest,rows,selected,repeats)
            if previous.get('complete') or len(rows)==len(plan['schedule']): return previous
        else:
            rows=[]
            save(manifest_path,manifest);save(result_path,result_report(manifest,rows,selected,repeats))
        report=result_report(manifest,rows,selected,repeats)
        for slot in plan['schedule'][len(rows):]:
            if fingerprint(ROOT)['sha256']!=manifest['source']['sha256'] or identity()!=manifest['suite_identity']:
                save(result_path,result_report(manifest,rows,selected,repeats,'source or dataset changed before attempt'))
                raise RuntimeError('frozen experiment changed; preserve partial results')
            s=by_id[slot['id']];folder=output/slot['directory']
            if folder.exists():
                # A committed repeat receipt may precede an interrupted
                # aggregate publication. Recover only this exact slot.
                saved=load_dict(folder/'repeat_row.json')
                if saved and all(saved.get(k)==slot[k] for k in ('id','repeat_index','attempt_id','directory')):
                    row=saved
                else:
                    row=interrupted_row(s,folder)
            else:
                row=attempt(s,folder,timeout,max_steps)
            row.update(repeat_index=slot['repeat_index'],attempt_id=slot['attempt_id'],directory=slot['directory'])
            if fingerprint(ROOT)['sha256']!=manifest['source']['sha256'] or identity()!=manifest['suite_identity']:
                row.update(measurement_error=True,eligible_for_capability_metrics=False)
                row['grade']['measurement_error']='source changed during attempt'
                rows.append(row);save(folder/'repeat_row.json',row)
                save(result_path,result_report(manifest,rows,selected,repeats,'source or dataset changed during attempt'))
                raise RuntimeError('frozen experiment changed during attempt')
            rows.append(row);save(folder/'repeat_row.json',row)
            blocked=row['agent']['outcome']=='environment_blocked'
            report=result_report(manifest,rows,selected,repeats,'provider unavailable before execution' if blocked else None)
            save(result_path,report)
            print(json.dumps({'completed':len(rows),'scheduled':len(plan['schedule']),'round':slot['repeat_index'],'id':s.id,
                              'route_match':row['route']['matches'],'outcome':row['agent']['outcome'],'artifact_passed':row['artifact_passed'],
                              'joint_rate':report['stability']['joint_success_rate']},ensure_ascii=True),flush=True)
            if blocked:break
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    action=parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--plan',action='store_true');action.add_argument('--run',action='store_true');action.add_argument('--resume',action='store_true')
    parser.add_argument('--output',type=Path);parser.add_argument('--controls',type=Path)
    parser.add_argument('--repeats',type=int,default=REPEATS);parser.add_argument('--timeout',type=int,default=300);parser.add_argument('--max-steps',type=int,default=80)
    args=parser.parse_args()
    if not 2<=args.repeats<=10 or not 30<=args.timeout<=3600 or not 1<=args.max_steps<=200:
        parser.error('repeats 2..10, timeout 30..3600, max-steps 1..200')
    if args.plan:
        print(json.dumps(sample_plan(select(),args.repeats),indent=2,ensure_ascii=True));return
    if not args.output or not args.controls:parser.error('run/resume requires --output and --controls')
    report=run(args.output.resolve(),args.controls.resolve(),args.timeout,args.max_steps,args.repeats,resume=args.resume)
    print(json.dumps({'complete':report['complete'],'stability':report['stability']['joint_stability'],
                      'joint_success':report['stability']['joint_success_rate'],'stop_reason':report['stop_reason']},ensure_ascii=True))
    raise SystemExit(0 if report['complete'] else 2)


if __name__=='__main__':main()
