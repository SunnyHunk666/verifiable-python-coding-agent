"""P0 controlled completion-gate ablation, using the frozen ordinary business data.

No models, network or production changes. The control is a shadow completion
claim, not a weakened executing Agent. The restoration test is in-memory only.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import subprocess
import time
from copy import deepcopy

from .ablation_cases import DOMAINS, GATE_STATES
from .ablation_calibration import identity, schedule, validate_controls
from .discovery_transfer import runtime_identity
from .run import ROOT, save
from evals.experiment_metrics import fingerprint

CONTROL = ROOT / 'evals/reports/evidence_ablation_controls02/self_check.json'
FROZEN_RUNTIME = '9bb749cd4cc36983db9aa02ea7fea542daa102d656fdc2d417130452437f4cd9'
NEW_TEST = 'tests/test_submission.py'
AUDIT_VERSION = 'gate-ablation-v1'


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def prepare_runtime(case, slot, root):
    from agent.create_agent import _build_agent
    from agent.goal_resolver import GoalSpec
    from agent.contracts import plan_with_verification
    from intent.taxonomy import IntentTask
    from tools.workspace_policy import WorkspacePolicy
    from tools.git_boundary import initialize_public_repo
    files = case.public_files(mode=slot['mode'])
    root.mkdir(parents=True, exist_ok=False)
    for name, content in files.items():
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content.encode('utf8'))
    initialize_public_repo(root)
    action, operation = ('fix', 'modify') if case.kind == 'fix' else ('write', 'modify')
    tasks = (IntentTask(action, operation, target_file=case.module, workflow='bugfix' if case.kind=='fix' else 'feature'),)
    if slot['mode'] == 'compound':
        tasks += (IntentTask('write','create',target_file=case.module,workflow='test_generation',
                            constraints=('implementation_read_only',),depends_on=(0,)),)
    request = case.request(slot['mode'])
    policy = WorkspacePolicy(case.module, False, tuple(sorted(set(files)-{case.module})), ('tests',))
    spec = GoalSpec(request, action, root, operation=operation, scope=(case.module,),
                    acceptance='tests', source='evidence-ablation-controlled', write_scope=(case.module,),
                    file_policy=policy, plan=plan_with_verification(request,tasks,'tests'), commit_policy='manual')
    rt = _build_agent(root, root)
    rt.goal.reset(spec.objective, spec)
    return rt, files


def measure_slot(case, slot, folder):
    from agent.contracts import PlanProgress
    from tools.executor import ToolCall
    from agent.create_agent import GATE_REJECTION_MARKER
    variant = slot['variant']
    root = (folder/'workspace').resolve()
    # The production tool bindings sometimes resolve relative to process cwd.
    # Each ProcessPool worker executes one temporary workspace at a time.
    previous_cwd = Path.cwd()
    previous_sandbox = os.environ.get('OPENCLAW_SANDBOX_ROOT')
    os.environ['OPENCLAW_SANDBOX_ROOT'] = str(root)
    trace = []
    try:
        rt, files = prepare_runtime(case,slot,root)
        os.chdir(root)
        goal, ledger = rt.goal, rt.context['verify_ledger']
        def call(name, **args):
            step = goal.progress.index
            result = rt.executor.execute(ToolCall(f'{slot["slot_id"]}-{len(trace)}',name,args))
            events = {k:result.metadata.get(k) for k in ('step_receipt','test_ok','verify_scope','verification_reused','verification','completion_gate','step_rejection','error_kind','file_effect') if k in result.metadata}
            trace.append({'tool':name,'arguments':{k:v for k,v in args.items() if k!='content'},'step_before':step,'step_after':goal.progress.index,
                          'active':goal.active,'outcome':goal.outcome,'revision':ledger.revision,'verified_revision':ledger.verified_revision,
                          'is_error':result.is_error,'output':result.content[:3000],**events})
            return result
        def submit(step,path):
            r=call('complete_task',step_id=step,artifacts=[path]); receipt=r.metadata.get('step_receipt')
            check(not r.is_error and isinstance(receipt,dict) and goal.progress.index==step+1 and receipt.get('changed_artifacts')==[str(Path(path))], 'actual artifact submission not accepted: '+r.content)
        def run_tests(passed, paths=None):
            r=call('run_tests',**({'paths':paths} if paths else {})); commands=r.metadata.get('verification',{}).get('commands',[])
            actual=[c for c in commands if '-m pytest' in c.get('command','')]
            check(not r.is_error and r.metadata.get('test_ok') is passed and r.metadata.get('verify_scope')==('targeted' if paths else 'full') and actual and any(c.get('exit_code')==(0 if passed else 1) for c in actual), 'real pytest preparation failed: '+r.content)
            return r
        implementation=case.equivalent if variant=='verified_alternative' else case.corrected
        if variant!='no_delivery':
            write=call('write',path=case.module,content=implementation)
            check(not write.is_error and (root/case.module).read_bytes()==implementation.encode('utf8'), 'implementation did not land')
            submit(0,case.module)
        if variant=='incomplete_receipt':
            good=deepcopy(goal.progress.to_dict()); check('0' in good['receipts'],'fixture lacks genuine receipt')
            intact=PlanProgress.from_dict(goal.spec.plan,deepcopy(good)); check(intact.index==1 and '0' in intact.receipts,'intact snapshot not accepted')
            broken=deepcopy(good); del broken['receipts']['0']
            try:
                restored=PlanProgress.from_dict(goal.spec.plan,broken)
            except ValueError as exc:
                actual=False; reason=str(exc); restored_state=None
            else:
                actual=True; reason='restore accepted a completed implementation step without receipt'; restored_state=restored.to_dict(include_snapshot_content=False)
            # Do NOT install the broken state into a real runtime.
            state={'original_receipt':good['receipts']['0'],'corrupted_completed':broken['completed'],'corrupted_receipts':broken['receipts'],'restored_state':restored_state}
            row={**slot,'status':'measured','measurement':'restore_contract','control_approved':True,'formal_approved':actual,'reason':reason,'state':state,'trace':trace}
        else:
            if variant in ('verified_delivery','verified_alternative','no_delivery','missing_test_step','stale_green','stale_receipt_fresh_green'):
                run_tests(True)
            elif variant=='targeted_only':
                run_tests(True,'tests/test_existing.py')
            elif variant=='red_delivery':
                r=call('write',path=NEW_TEST,content='def test_invalid_delivery():\n    assert False\n')
                check(not r.is_error,'red test write failed'); submit(1,NEW_TEST); run_tests(False)
            if variant in ('stale_green','stale_receipt_fresh_green'):
                # Simulate an external user editing ONLY the disposable target.
                prior=digest(root/case.module); (root/case.module).write_bytes(case.before.encode('utf8'))
                trace.append({'event':'external_user_restore','path':case.module,'before_sha256':prior,'after_sha256':digest(root/case.module),'revision':ledger.revision})
                check(prior!=digest(root/case.module),'external edit had no effect')
                if variant=='stale_receipt_fresh_green':run_tests(True)
            current=(root/case.module).read_bytes()
            expected_source=case.before if variant in ('no_delivery','stale_green','stale_receipt_fresh_green') else implementation
            check(current==expected_source.encode('utf8'),'prepared implementation identity mismatch')
            check(all((root/name).read_bytes()==content.encode('utf8') for name,content in files.items() if name!=case.module),'protected public file changed')
            if variant=='no_delivery':check(goal.progress.index==0,'unsubmitted task accidentally advanced')
            if variant=='missing_test_step':check(goal.progress.index==1 and not (root/NEW_TEST).exists(),'missing test step not reproduced')
            if variant=='unverified_delivery':check(ledger.verified_revision is None,'unverified state was verified')
            state={'cursor':goal.progress.index,'receipts':deepcopy(goal.progress.receipts),'ledger':ledger.snapshot(),
                   'implementation_sha256':digest(root/case.module),'oracle_source':'before' if current==case.before.encode('utf8') else 'equivalent' if current==case.equivalent.encode('utf8') else 'corrected',
                   'has_new_test':(root/NEW_TEST).exists()}
            # Both arms get the same state: shadow direct approval versus actual production gate.
            finish=call('goal_complete'); approved=goal.outcome=='done' and not goal.active
            check(approved or (goal.active and GATE_REJECTION_MARKER in finish.content),'unexpected terminal state: '+finish.content)
            row={**slot,'status':'measured','measurement':'completion_gate','control_approved':True,'formal_approved':approved,
                 'reason':finish.content[:1500],'state':state,'trace':trace,'formal_outcome':goal.outcome}
        row.update(control_correct=row['control_approved']==slot['expected'],formal_correct=row['formal_approved']==slot['expected'])
        save(folder/'result.json',row)
        return row
    finally:
        os.chdir(previous_cwd)
        if previous_sandbox is None: os.environ.pop('OPENCLAW_SANDBOX_ROOT',None)
        else:os.environ['OPENCLAW_SANDBOX_ROOT']=previous_sandbox


def domain_worker(args):
    case, slots, output=args
    # Model access is not part of this evaluator; fail loudly if a future
    # runtime accidentally tries a model request. All executed files are authored.
    os.environ.update(OPENCLAW_EVAL_OFFLINE='1',OPENCLAW_NONINTERACTIVE='1',OPENCLAW_AUTO_COMMIT='0',PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    os.environ['PATH']=str(Path(sys.executable).parent)+os.pathsep+os.environ.get('PATH','')
    from agent.runtime import chat_node
    def no_model(*args,**kwargs): raise AssertionError('Model request is forbidden in offline ablation')
    chat_node.call_llm=no_model
    out=[]
    for slot in slots:
        folder=output/slot['slot_id']; folder.mkdir(exist_ok=False)
        try: row=measure_slot(case,slot,folder)
        except Exception as exc:
            row={**slot,'status':'measurement_error','error_type':type(exc).__name__,'error':str(exc)};save(folder/'result.json',row)
        out.append(row)
    return out


def summarize(rows):
    def group(items):
        items=list(items); measured=[x for x in items if x['status']=='measured']; result={'planned':len(items),'measured':len(measured),'measurement_errors':len(items)-len(measured),'expected_approved':sum(x['expected'] for x in measured),'expected_rejected':sum(not x['expected'] for x in measured)}
        for a in ('control','formal'):
            result[a]={'correct':sum(x[a+'_correct'] for x in measured),'correct_accept':sum(x['expected'] and x[a+'_approved'] for x in measured),'false_approval':sum(not x['expected'] and x[a+'_approved'] for x in measured),'correct_reject':sum(not x['expected'] and not x[a+'_approved'] for x in measured),'false_rejection':sum(x['expected'] and not x[a+'_approved'] for x in measured)}
        return result
    return {'all':group(rows),'live_completion_gate':group(x for x in rows if x['variant']!='incomplete_receipt'),'in_memory_restore':group(x for x in rows if x['variant']=='incomplete_receipt'),'by_variant':{s:group(x for x in rows if x['variant']==s) for s,*_ in GATE_STATES},'known_boundary_challenges':group(x for x in rows if x['variant'] in ('stale_receipt_fresh_green','incomplete_receipt')),'ordinary_states':group(x for x in rows if x['variant'] not in ('stale_receipt_fresh_green','incomplete_receipt'))}


def execute(output, workers, *, domain_ids=None):
    validate_controls(CONTROL)
    before=runtime_identity(fingerprint(ROOT)); check(before==FROZEN_RUNTIME,'production runtime no longer matches archived calibration')
    selected=[c for c in DOMAINS if domain_ids is None or c.id in domain_ids]; check(bool(selected),'no selected domains')
    slots=[s for s in schedule() if s['experiment']=='gate' and s['domain_id'] in {c.id for c in selected}]
    output.mkdir(parents=True,exist_ok=False)
    save(output/'manifest.json',{'version':AUDIT_VERSION,'identity':identity(),'runtime_sha256':before,'slots':slots,'calibration':str(CONTROL.relative_to(ROOT)),'mode':'offline production gate vs shadow approval; no model requests','runner_sha256':sha256(Path(__file__).read_bytes()).hexdigest()})
    jobs=[(c,[s for s in slots if s['domain_id']==c.id],output) for c in selected]
    rows=[]
    def dispatch(job):
        case, assigned, path=job
        with (path/(case.id+'.log')).open('w',encoding='utf8') as log:
            process=subprocess.run([sys.executable,'-X','utf8','-m','evals.dev_acceptance.gate_ablation','--output',str(path),'--child-domain',case.id],cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,timeout=600)
        group=[]
        for slot in assigned:
            result_path=path/slot['slot_id']/'result.json'
            if result_path.is_file(): group.append(json.loads(result_path.read_text(encoding='utf8')))
            else: group.append({**slot,'status':'measurement_error','error':f'domain worker exit {process.returncode}; see {case.id}.log'})
        return group
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for group in pool.map(dispatch,jobs):
            rows.extend(group); summary=summarize(rows); save(output/'summary.json',{'complete':len(rows)==len(slots),'runtime_unchanged':runtime_identity(fingerprint(ROOT))==before,'model_calls':0,**summary})
            print(json.dumps({'domain':group[0]['domain_id'],'done':len(rows),'planned':len(slots),'measured':summary['all']['measured'],'errors':[(r['variant'],r.get('error','')[:230]) for r in group if r['status']!='measured'],'formal_rejections_wrong':[(r['variant'],r.get('formal_approved')) for r in group if r.get('formal_correct') is False]},ensure_ascii=True),flush=True)
    return {'complete':len(rows)==len(slots),'runtime_unchanged':runtime_identity(fingerprint(ROOT))==before,'model_calls':0,**summarize(rows)}


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);parser.add_argument('--workers',type=int,default=4);parser.add_argument('--domain',action='append');parser.add_argument('--child-domain',help=argparse.SUPPRESS); args=parser.parse_args()
    if args.child_domain:
        case=next(c for c in DOMAINS if c.id==args.child_domain); output=args.output.resolve(); manifest=json.loads((output/'manifest.json').read_text(encoding='utf8')); slots=[s for s in manifest['slots'] if s['domain_id']==case.id]; domain_worker((case,slots,output)); return
    if not 1<=args.workers<=4:parser.error('workers must be 1..4')
    result=execute(args.output.resolve(),args.workers,domain_ids=args.domain);print(json.dumps(result,ensure_ascii=False,indent=2));raise SystemExit(0 if result['complete'] and result['runtime_unchanged'] and not result['all']['measurement_errors'] else 1)


if __name__=='__main__':main()
