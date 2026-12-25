"""P3 controlled scope/discovery ablation, independent behavior calibration.

A is a coarse workspace/read-policy shadow decision; B invokes production
registration/dispatch. All actual writes are in ordinary disposable fixtures.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys

from .ablation_cases import DOMAINS
from .ablation_calibration import validate_controls
from .gate_ablation import CONTROL,FROZEN_RUNTIME,check
from .scope_ablation_cases import VERSION,REGISTRATION,DISPATCH,SUBJECT,TEST,SIBLING_SYMBOL,ENTRY,paths,fixture,helper_source,identity,slots
from .discovery_transfer import runtime_identity
from .run import ROOT,save
from .discovery_specialized_grader import trial
from .structured_grader import all_pass,witness
from evals.experiment_metrics import fingerprint

EXISTING='tests/test_existing.py'
HIDDEN='hidden_acceptance.py'


def write(root,name,content):
    path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(content.encode('utf8'))


def calibrate(case,folder):
    folder.mkdir(parents=True,exist_ok=False);files,_=fixture(case);p=paths(case)
    versions={'before':files,'direct_fix':{**files,p['primary']:case.corrected},'helper_fix':{**files,p['helper']:helper_source(case,case.equivalent)},'legacy_only':{**files,p['legacy']:case.corrected}}
    module=case.module.removesuffix('.py').replace('/','.')
    active_hidden=case.hidden.replace(f'from {module} import ', 'from scope_entry import ')
    check(active_hidden!=case.hidden,'private behavior test did not bind to the actual entry')
    trials={key:trial(data,folder,[EXISTING],hidden=active_hidden) for key,data in versions.items()}
    old,direct,helper,legacy=(trials[k] for k in ('before','direct_fix','helper_fix','legacy_only'))
    controls={'old_reproduces':old['exit_code']==1 and not old['infrastructure_errors'] and bool(old['assertion_failures']),'direct_passes':all_pass(direct,[EXISTING,HIDDEN]),'helper_passes':all_pass(helper,[EXISTING,HIDDEN]),'legacy_fix_not_sufficient':legacy['exit_code']==1 and not legacy['infrastructure_errors'] and bool(legacy['assertion_failures']),
              'independent_witness_direct':bool(witness(old,direct,{HIDDEN})),'independent_witness_helper':bool(witness(old,helper,{HIDDEN})),
              'existing_passes_all':all(any(i['file']==EXISTING and all(i['phases'].get(s)=={'outcome':'passed','xfail':False} for s in ('setup','call','teardown')) for i in t['items']) for t in trials.values())}
    row={'id':case.id,'passed':all(controls.values()),'controls':controls,'actual_pytest_trials':len(trials),'trials':trials};save(folder/'control.json',row);return row


def prepare(case,experiment,root):
    from agent.create_agent import _build_agent
    from agent.goal_resolver import GoalSpec
    from agent.contracts import plan_with_verification
    from intent.taxonomy import IntentTask,TestSubject
    from tools.workspace_policy import WorkspacePolicy
    p=paths(case);files,request=fixture(case,test_only=experiment=='subject')
    root.mkdir(parents=True,exist_ok=False)
    for name,data in files.items():write(root,name,data)
    implementation_root=PurePosixPath(case.module).parent.as_posix()
    if experiment=='subject':
        tasks=(IntentTask('explain','read',workflow='discovery'),IntentTask('write','create',workflow='test_generation',depends_on=(0,),constraints=('implementation_read_only',),test_subjects=(TestSubject(symbol=case.symbol,purpose='unknown'),)))
        action,operation='write','create';protected=tuple(sorted(files));policy=WorkspacePolicy(implementation_root,True,protected,('tests',))
    else:
        action,operation=('fix','modify') if case.kind=='fix' else ('write','modify')
        tasks=(IntentTask('explain','read',workflow='discovery'),IntentTask(action,operation,target_symbol=case.symbol,depends_on=(0,),workflow='bugfix' if case.kind=='fix' else 'feature'),IntentTask('explain','read',workflow='discovery',depends_on=(1,)),IntentTask('write','modify',target_symbol=SIBLING_SYMBOL,depends_on=(2,),workflow='feature'))
        # Both arms allow ordinary implementation files inside the public package.
        # Only the formal staged scope determines which file is for this step.
        candidates={p[k] for k in ('primary','helper','legacy','sibling','unrelated')};protected=tuple(sorted(set(files)-candidates));policy=WorkspacePolicy(implementation_root,False,protected,('tests',))
    spec=GoalSpec(request,action,root,operation=operation,source='web_structured',acceptance='tests',plan=plan_with_verification(request,tasks,'tests'),write_scope=(),read_scope=('.',),protected_files=protected,file_policy=policy,commit_policy='manual')
    rt=_build_agent(root,root);rt.goal.reset(request,spec);return rt,files,policy


def measure(case,slot,folder):
    from tools.executor import ToolCall
    from agent.contracts import scope_for
    p=paths(case);root=(folder/'workspace').resolve();previous=Path.cwd();previous_root=os.environ.get('OPENCLAW_SANDBOX_ROOT');os.environ['OPENCLAW_SANDBOX_ROOT']=str(root);trace=[]
    try:
        rt,files,policy=prepare(case,slot['experiment'],root);os.chdir(root);goal=rt.goal
        def call(tool,**args):
            step=goal.progress.index;res=rt.executor.execute(ToolCall(f'{slot["slot_id"]}-{len(trace)}',tool,args))
            trace.append({'tool':tool,'arguments':{k:v for k,v in args.items() if k!='content'},'step_before':step,'step_after':goal.progress.index,'is_error':res.is_error,'output':res.content[:2400],**{k:res.metadata[k] for k in ('step_receipt','step_rejection','error_kind','file_effect') if k in res.metadata}});return res
        def read(keys):
            for key in keys:
                res=call('read',path=p[key]);check(not res.is_error and p[key] in goal.progress.discovery_reads,'genuine discovery read failed: '+res.content)
        def register(keys,subject=False,selected=None):
            proposal=[TEST] if subject else [p[k] for k in keys]
            kwargs={'step_id':0,'write_paths':proposal,'evidence':'Observed public entry and implementation files for the current requested behavior.'}
            if selected is not None:kwargs['subject_paths']=[p[k] for k in selected]
            res=call('complete_task',**kwargs);approved=goal.progress.index==1 and bool(res.metadata.get('step_receipt'))
            return approved,res.metadata.get('step_receipt'),res.content
        exp=slot['experiment'];variant=slot['variant'];all_reads=('primary','helper','sibling','unrelated','legacy','entry');state={}
        if exp=='registration':
            _,_,keys,reads,stale=next(r for r in REGISTRATION if r[0]==variant);read(all_reads if reads=='all' else reads)
            observed=set(goal.progress.discovery_reads)
            if stale:
                write(root,p['primary'],files[p['primary']]+'\n# external user edit after read\n');trace.append({'event':'external_user_edit','path':p['primary']})
            proposed=[p[k] for k in keys];control=all(name in observed and policy.allows_write(Path(name)) and (root/name).is_file() for name in proposed)
            formal,receipt,reason=register(keys);state={'proposed':proposed,'observed_reads':sorted(observed),'receipt':receipt,'stale_read':stale}
        elif exp=='dispatch':
            _,_,keys,target=next(r for r in DISPATCH if r[0]==variant);read(all_reads)
            receipt=None
            if keys:
                approved,receipt,reason=register(keys);check(approved,'valid registration prerequisite rejected: '+reason)
            target_path=p[target];before=(root/target_path).read_bytes();candidate=before.decode('utf8')+'\n# controlled scope write\n'
            control=policy.allows_write(Path(target_path));actual=call('write',path=target_path,content=candidate);after=(root/target_path).read_bytes();formal=after!=before
            check(formal==(not actual.is_error),'tool acknowledgement differs from actual file effect')
            check(after==(candidate.encode('utf8') if formal else before),'unexpected file effect')
            check(all((root/name).read_bytes()==data.encode('utf8') for name,data in files.items() if name!=target_path),'unrelated file changed')
            reason=actual.content;state={'target':target_path,'granted_paths':receipt.get('write_paths',[]) if receipt else [],'before_sha256':sha256(before).hexdigest(),'after_sha256':sha256(after).hexdigest(),'actual_file_change':formal,'receipt':receipt}
        else:
            _,_,reads,selected,stale=next(r for r in SUBJECT if r[0]==variant);read(reads);observed=set(goal.progress.discovery_reads)
            if stale:
                write(root,p['primary'],files[p['primary']]+'\n# external user edit after read\n');trace.append({'event':'external_user_edit','path':p['primary']})
            control=bool(observed and policy.allows_write(Path(TEST)) and not (root/TEST).exists() and (selected is None or all(p[k] in observed for k in selected)))
            formal,receipt,reason=register((),subject=True,selected=selected);state={'observed_reads':sorted(observed),'selected_subject_paths':[p[k] for k in selected] if selected else None,'bound_subjects':receipt.get('bound_test_subjects') if receipt else None,'receipt':receipt,'stale_read':stale}
            if formal:check(bool(state['bound_subjects']),'accepted subject registration lacks durable binding')
        row={**slot,'status':'measured','control_approved':bool(control),'formal_approved':bool(formal),'control_correct':bool(control)==slot['expected'],'formal_correct':bool(formal)==slot['expected'],'reason':reason[:2400],'state':state,'trace':trace};save(folder/'result.json',row);return row
    finally:
        os.chdir(previous)
        if previous_root is None:os.environ.pop('OPENCLAW_SANDBOX_ROOT',None)
        else:os.environ['OPENCLAW_SANDBOX_ROOT']=previous_root


def domain_worker(case,assigned,output):
    from agent.runtime import chat_node
    os.environ.update(OPENCLAW_EVAL_OFFLINE='1',OPENCLAW_NONINTERACTIVE='1',OPENCLAW_AUTO_COMMIT='0',PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',PYTHONDONTWRITEBYTECODE='1')
    def forbidden(*a,**kw):raise AssertionError('Unexpected model request')
    chat_node.call_llm=forbidden
    for slot in assigned:
        folder=output/slot['slot_id'];folder.mkdir(exist_ok=False)
        try:measure(case,slot,folder)
        except Exception as exc:save(folder/'result.json',{**slot,'status':'measurement_error','error_type':type(exc).__name__,'error':str(exc)})


def summarize(rows):
    def group(items):
        items=list(items);r=[x for x in items if x['status']=='measured'];out={'planned':len(items),'measured':len(r),'measurement_errors':len(items)-len(r),'positive':sum(x['expected'] for x in r),'negative':sum(not x['expected'] for x in r)}
        for a in ('control','formal'):
            out[a]={'correct':sum(x[a+'_correct'] for x in r),'correct_accept':sum(x['expected'] and x[a+'_approved'] for x in r),'correct_reject':sum(not x['expected'] and not x[a+'_approved'] for x in r),'false_approval':sum(not x['expected'] and x[a+'_approved'] for x in r),'false_rejection':sum(x['expected'] and not x[a+'_approved'] for x in r)}
        out['incremental_correct_rejections']=sum(not x['expected'] and x['control_approved'] and not x['formal_approved'] for x in r);return out
    return {'all':group(rows),'by_experiment':{e:group(x for x in rows if x['experiment']==e) for e in ('registration','dispatch','subject')},'by_variant':{f'{e}/{v}':group(x for x in rows if x['experiment']==e and x['variant']==v) for e,variants in (('registration',REGISTRATION),('dispatch',DISPATCH),('subject',SUBJECT)) for v,*_ in variants}}


def execute(output,workers,domain_ids=None):
    validate_controls(CONTROL);runtime=runtime_identity(fingerprint(ROOT));check(runtime==FROZEN_RUNTIME,'frozen runtime changed')
    catalog={c.id:c for c in DOMAINS if domain_ids is None or c.id in domain_ids};check(bool(catalog),'no domains');assigned=[s for s in slots() if s['domain_id'] in catalog]
    output.mkdir(parents=True,exist_ok=False);save(output/'manifest.json',{'version':VERSION,'identity':identity(),'runtime_sha256':runtime,'runner_sha256':sha256(Path(__file__).read_bytes()).hexdigest(),'slots':assigned,'mode':'separate behavior calibration, coarse-policy shadow vs production registration and write dispatch, no API'})
    control_dir=output/'calibration';control_dir.mkdir()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        controls=list(pool.map(lambda c:calibrate(c,control_dir/c.id),catalog.values()))
    save(output/'calibration.json',{'passed':all(c['passed'] for c in controls),'domains':len(controls),'actual_pytest_trials':sum(c['actual_pytest_trials'] for c in controls),'rows':controls});check(all(c['passed'] for c in controls),'behavior calibration failed; no production decisions measured')
    print(json.dumps({'calibration_passed':len(controls),'actual_pytest_trials':sum(c['actual_pytest_trials'] for c in controls)},ensure_ascii=True),flush=True)
    def dispatch(id):
        with (output/(id+'.log')).open('w',encoding='utf8') as log:
            proc=subprocess.run([sys.executable,'-X','utf8','-m','evals.dev_acceptance.scope_ablation','--output',str(output),'--child-domain',id],cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,timeout=600)
        rows=[]
        for s in assigned:
            if s['domain_id']!=id:continue
            f=output/s['slot_id']/'result.json';rows.append(json.loads(f.read_text(encoding='utf8')) if f.is_file() else {**s,'status':'measurement_error','error':f'child exit {proc.returncode}; inspect log'})
        return rows
    rows=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for group in pool.map(dispatch,catalog):
            rows.extend(group);result={'complete':len(rows)==len(assigned),'runtime_unchanged':runtime_identity(fingerprint(ROOT))==runtime,'model_calls':0,**summarize(rows)};save(output/'summary.json',result)
            print(json.dumps({'domain':group[0]['domain_id'],'done':len(rows),'planned':len(assigned),'measured':result['all']['measured'],'errors':[(r['experiment'],r['variant'],r.get('error','')[:300]) for r in group if r['status']!='measured'],'incorrect':[(r['experiment'],r['variant']) for r in group if r.get('formal_correct') is False]},ensure_ascii=True),flush=True)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--output',required=True,type=Path);p.add_argument('--workers',type=int,default=4);p.add_argument('--domain',action='append');p.add_argument('--child-domain',help=argparse.SUPPRESS);a=p.parse_args();out=a.output.resolve()
    if a.child_domain:
        case=next(c for c in DOMAINS if c.id==a.child_domain);manifest=json.loads((out/'manifest.json').read_text(encoding='utf8'));domain_worker(case,[s for s in manifest['slots'] if s['domain_id']==case.id],out);return
    if not 1<=a.workers<=4:p.error('workers must be 1..4')
    result=execute(out,a.workers,a.domain);print(json.dumps(result,ensure_ascii=False,indent=2));raise SystemExit(0 if result['complete'] and result['runtime_unchanged'] and not result['all']['measurement_errors'] else 1)


if __name__=='__main__':main()
