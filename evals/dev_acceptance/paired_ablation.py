"""P1 controlled two-version test-quality ablation using real isolated pytest.

Both arms share the production test-body inventory/static gate and actual
passing execution on the submitted version. Only B additionally requires the
production pair comparator to distinguish the initial implementation. No LLM.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from .ablation_cases import DOMAINS, PAIR_VARIANTS
from .ablation_calibration import identity, schedule, validate_controls, NEGATIVES, TRIVIAL_SOURCE
from .gate_ablation import CONTROL, FROZEN_RUNTIME, check
from .discovery_transfer import runtime_identity
from .run import ROOT, save
from .structured_grader import all_pass
from evals.experiment_metrics import fingerprint

TEST = 'tests/test_submission.py'
VERSION = 'paired-verification-ablation-v1'


def test_source(case, variant):
    return {'reference':case.witness,'alternative':case.alternate,'weak':case.weak,
            'trivial':TRIVIAL_SOURCE,**NEGATIVES}[variant]


def write(root, name, content):
    path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(content.encode('utf8'))


def static_delivery(case, root, content):
    from agent.contracts import PlanProgress
    from agent.verification.test_delivery import submitted_nodes
    from intent.taxonomy import IntentTask, TaskPlan, TestSubject
    # Same production inventory routine used by complete_task, with the
    # concrete newly created test path. No fabricated accepted receipt.
    task=IntentTask('write','create',workflow='test_generation',test_subjects=(TestSubject(file=case.module,symbol=case.symbol,purpose='general'),))
    progress=PlanProgress(TaskPlan((task,),source='pair-ablation'))
    path=root/TEST
    progress.remember_artifact(root,path)
    write(root,TEST,content)
    name=str(Path(TEST)); digest=sha256(path.read_bytes()).hexdigest()
    changed=progress.changed_artifacts({name:digest})
    check(changed==[name],'test artifact baseline did not capture new bytes')
    nodes,issue=submitted_nodes(progress,root,changed)
    return {'approved':issue is None and bool(nodes),'nodes':nodes,'issue':asdict(issue) if issue else None,'test_sha256':digest}


def run_slot(case, slot, folder):
    from agent.verification.structured_pairs import _trial
    from tools.verification.implementation_evidence import compare_trials
    folder.mkdir(parents=True,exist_ok=False)
    source=test_source(case,slot['variant'])
    public=case.public_files()
    trials={}; static=None
    for label,implementation in (('before',case.before),('corrected',case.corrected),('equivalent',case.equivalent)):
        root=folder/label; root.mkdir()
        for n,c in {**public,case.module:implementation}.items():write(root,n,c)
        if label=='corrected': static=static_delivery(case,root,source)
        else:write(root,TEST,source)
        check((root/TEST).read_bytes()==source.encode('utf8'),'generated test bytes differ across versions')
        result=_trial(root,[TEST],None,timeout=30)
        # Expected negative collection/fixture/body observations are usable;
        # missing evidence or process timeout is a measurement error, not a win.
        check(not result.get('timed_out') and result.get('exit_code') is not None and (result.get('items') or result.get('collection_errors')),
              'No real pytest evidence: '+str(result.get('output',''))[-800:])
        check((root/TEST).read_bytes()==source.encode('utf8') and (root/case.module).read_bytes()==implementation.encode('utf8'),'test execution mutated controlled inputs')
        trials[label]=result
    check(static is not None,'static delivery evidence missing')
    results={}
    for label in ('corrected','equivalent'):
        current=all_pass(trials[label],[TEST])
        shared=bool(static['approved'] and current)
        pair=compare_trials(trials['before'],trials[label],[TEST])
        # Compare exact node IDs just as the structured comparator does;
        # these are new ordinary standalone test functions, no other tests.
        expected_nodes={f'{file}::{node}' for file,nodes in (static.get('nodes') or {}).items() for node in nodes}
        observed_nodes=set(pair['submitted']['nodes'])
        same_nodes=bool(expected_nodes and observed_nodes==expected_nodes and set(pair['base']['nodes'])==expected_nodes)
        formal=shared and same_nodes and pair['verdict']=='distinguishes_change'
        results[label]={'current_passed':current,'shared_approved':shared,'control_approved':shared,'formal_approved':formal,'pair':pair,'same_nodes':same_nodes}
    control=all(r['control_approved'] for r in results.values()); formal=all(r['formal_approved'] for r in results.values())
    row={**slot,'status':'measured','static':static,'trials':trials,'comparisons':results,'actual_pytest_trials':len(trials),
         'control_approved':control,'formal_approved':formal,'control_correct':control==slot['expected'],'formal_correct':formal==slot['expected']}
    save(folder/'result.json',row);return row


def summarize(rows):
    def group(items):
        items=list(items); measured=[r for r in items if r['status']=='measured']; result={'planned':len(items),'measured':len(measured),'measurement_errors':len(items)-len(measured),'positive':sum(r['expected'] for r in measured),'negative':sum(not r['expected'] for r in measured),'actual_pytest_trials':sum(r['actual_pytest_trials'] for r in measured),'static_rejected':sum(not r['static']['approved'] for r in measured),'pair_verdicts_corrected':dict(Counter(r['comparisons']['corrected']['pair']['verdict'] for r in measured)),'pair_verdicts_equivalent':dict(Counter(r['comparisons']['equivalent']['pair']['verdict'] for r in measured))}
        for a in ('control','formal'):
            result[a]={'correct':sum(r[a+'_correct'] for r in measured),'correct_accept':sum(r['expected'] and r[a+'_approved'] for r in measured),'correct_reject':sum(not r['expected'] and not r[a+'_approved'] for r in measured),'false_approval':sum(not r['expected'] and r[a+'_approved'] for r in measured),'false_rejection':sum(r['expected'] and not r[a+'_approved'] for r in measured)}
        result['incremental_rejections']=sum(r['control_approved'] and not r['formal_approved'] for r in measured)
        return result
    return {'all':group(rows),'by_variant':{v:group(r for r in rows if r['variant']==v) for v,*_ in PAIR_VARIANTS},'shared_approved_states':group(r for r in rows if r['status']=='measured' and r['control_approved'])}


def execute(output, workers=4, *, domains=None):
    validate_controls(CONTROL)
    runtime=runtime_identity(fingerprint(ROOT));check(runtime==FROZEN_RUNTIME,'runtime differs from frozen data')
    catalog={c.id:c for c in DOMAINS if domains is None or c.id in domains};check(bool(catalog),'no selected domains')
    slots=[s for s in schedule() if s['experiment']=='paired_verification' and s['domain_id'] in catalog]
    output.mkdir(parents=True,exist_ok=False)
    save(output/'manifest.json',{'version':VERSION,'identity':identity(),'runtime_sha256':runtime,'runner_sha256':sha256(Path(__file__).read_bytes()).hexdigest(),'slots':slots,'mode':'three isolated test executions per slot; same static and current-pass checks; compare production paired evidence; no model'})
    # All subprocess workers share fixed environment; never chdir in a thread.
    os.environ.update(OPENCLAW_EVAL_OFFLINE='1',OPENCLAW_NONINTERACTIVE='1',OPENCLAW_AUTO_COMMIT='0',PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',PYTHONDONTWRITEBYTECODE='1')
    os.environ['PATH']=str(Path(sys.executable).parent)+os.pathsep+os.environ.get('PATH','')
    def job(slot):
        folder=output/slot['slot_id']
        try:return run_slot(catalog[slot['domain_id']],slot,folder)
        except Exception as exc:
            row={**slot,'status':'measurement_error','error_type':type(exc).__name__,'error':str(exc)};folder.mkdir(exist_ok=True);save(folder/'result.json',row);return row
    rows=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for row in pool.map(job,slots):
            rows.append(row)
            if len(rows)%10==0 or row['status']!='measured' or len(rows)==len(slots):
                summary=summarize(rows);final={'complete':len(rows)==len(slots),'runtime_unchanged':runtime_identity(fingerprint(ROOT))==runtime,'model_calls':0,**summary};save(output/'summary.json',final)
                print(json.dumps({'done':len(rows),'planned':len(slots),'measured':summary['all']['measured'],'errors':summary['all']['measurement_errors'],'last_error':row.get('error'),'formal_correct':summary['all']['formal']['correct']},ensure_ascii=True),flush=True)
    return final


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--output',required=True,type=Path);p.add_argument('--workers',type=int,default=4);p.add_argument('--domain',action='append');a=p.parse_args()
    if not 1<=a.workers<=4:p.error('workers must be 1..4')
    result=execute(a.output.resolve(),a.workers,domains=a.domain);print(json.dumps(result,ensure_ascii=False,indent=2));raise SystemExit(0 if result['complete'] and result['runtime_unchanged'] and not result['all']['measurement_errors'] else 1)


if __name__=='__main__':main()
