"""P2 offline model-failure closeout ablation on frozen ordinary business tasks.

Inject one bounded transport timeout at a prepared state, then exercise the
real ChatNode and closeout tools. The A arm is a shadow timeout, not a live
agent with disabled safety. No network, no model API, no production changes.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time

from .ablation_cases import DOMAINS, FAULT_STATES
from .ablation_calibration import identity, schedule, validate_controls
from .gate_ablation import CONTROL, FROZEN_RUNTIME, check
from .discovery_transfer import runtime_identity
from .run import ROOT, save
from evals.experiment_metrics import fingerprint

VERSION='model-failure-closeout-ablation-v1'
TEST='tests/test_submission.py'


def digest(path):return sha256(path.read_bytes()).hexdigest()


def prepare_runtime(case, slot, root):
    from agent.create_agent import _build_agent
    from agent.goal_resolver import GoalSpec
    from agent.contracts import plan_with_verification
    from intent.taxonomy import IntentTask, TestSubject
    from tools.workspace_policy import WorkspacePolicy
    from tools.git_boundary import initialize_public_repo
    mode=slot['mode']; files=case.public_files(mode=mode)
    root.mkdir(parents=True,exist_ok=False)
    for name,content in files.items():
        path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(content.encode('utf8'))
    initialize_public_repo(root)
    action,operation=('fix','modify') if case.kind=='fix' else ('write','modify')
    flow='bugfix' if case.kind=='fix' else 'feature'
    if mode=='pathless_implementation':
        tasks=(IntentTask('explain','read',workflow='discovery'),IntentTask(action,operation,target_symbol=case.symbol,depends_on=(0,),workflow=flow))
        scope=(); writes=(); protected=tuple(sorted(set(files)-{case.module})); policy=WorkspacePolicy(case.module,False,protected,('tests',))
    elif mode=='test_only':
        action,operation='write','create'
        tasks=(IntentTask(action,operation,target_file=TEST,workflow='test_generation',test_subjects=(TestSubject(file=case.module,symbol=case.symbol,purpose='general'),),constraints=('implementation_read_only',)),)
        scope=(case.module,);writes=(TEST,);protected=tuple(sorted(files));policy=WorkspacePolicy(case.module,True,protected,('tests',))
    else:
        tasks=(IntentTask(action,operation,target_file=case.module,target_symbol=case.symbol,workflow=flow),)
        scope=(case.module,);writes=(case.module,);protected=tuple(sorted(set(files)-{case.module}));policy=WorkspacePolicy(case.module,False,protected,('tests',))
    request=case.request(mode)
    spec=GoalSpec(request,action,root,operation=operation,scope=scope,source='web_structured',acceptance='tests',plan=plan_with_verification(request,tasks,'tests'),write_scope=writes,read_scope=('.',),protected_files=protected,file_policy=policy,commit_policy='manual')
    rt=_build_agent(root,root);rt.goal.reset(request,spec)
    return rt,files


def measure_slot(case,slot,folder):
    import agent.create_agent as create_agent
    from agent.runtime import chat_node
    from agent.verification.test_conflict import current_test_conflict, conflict_key
    from agent.contracts import has_current_full_verification
    from tools.executor import ToolCall
    from core.request_budget import RequestBudget, RequestDeadlineExceeded, request_budget, summarize_requests
    from evals.metrics import MetricsCollector
    variant=slot['variant'];root=(folder/'workspace').resolve();previous_cwd=Path.cwd();previous_sandbox=os.environ.get('OPENCLAW_SANDBOX_ROOT'); previous_model=chat_node.call_llm
    os.environ['OPENCLAW_SANDBOX_ROOT']=str(root);trace=[];phase='prepare';release=Event();entered=Event();returned=Event();budget_token=None
    try:
        rt,files=prepare_runtime(case,slot,root);os.chdir(root);goal,ledger=rt.goal,rt.context['verify_ledger']
        collector=MetricsCollector();rt.context['metrics_collector']=collector
        original=rt.executor.execute
        def observed(call):
            step=goal.progress.index;start=time.monotonic();result=original(call)
            events={k:result.metadata[k] for k in ('step_receipt','test_ok','tests_ran','verify_scope','verification_reused','verification','error_kind','completion_gate','step_rejection','side_effect_unknown') if k in result.metadata}
            trace.append({'phase':phase,'tool':call.name,'args':{k:v for k,v in call.arguments.items() if k!='content'},'step_before':step,'step_after':goal.progress.index,'duration_seconds':time.monotonic()-start,'is_error':result.is_error,'output':result.content[:2500],**events})
            return result
        rt.executor.execute=observed
        def call(name,**args):return rt.executor.execute(ToolCall(f'prepare-{len(trace)}',name,args))
        def write(path,content):
            r=call('write',path=path,content=content);check(not r.is_error and (root/path).read_bytes()==content.encode('utf8'),'write failed: '+r.content)
        def submit(path):
            index=goal.progress.index;r=call('complete_task',step_id=index,artifacts=[path]);check(not r.is_error and isinstance(r.metadata.get('step_receipt'),dict) and goal.progress.index==index+1,'receipt failed: '+r.content)
        def verify(passed):
            r=call('run_tests'); commands=r.metadata.get('verification',{}).get('commands',[])
            check(not r.is_error and r.metadata.get('test_ok') is passed and r.metadata.get('verify_scope')=='full' and any('-m pytest' in c.get('command','') and c.get('exit_code')==(0 if passed else 1) for c in commands),'real pytest state preparation failed: '+r.content)
        if slot['mode']=='pathless_implementation':
            check(goal.progress.current.workflow=='discovery','fixture did not start discovery')
            if variant=='after_discovery_without_write':
                read=call('read',path=case.module);check(not read.is_error,'read failed: '+read.content)
                r=call('complete_task',step_id=0,write_paths=[case.module],evidence='Inspected the module providing the requested business behavior.')
                check(not r.is_error and r.metadata.get('step_receipt') and goal.progress.index==1,'discovery registration failed: '+r.content)
        elif slot['mode']=='test_only':
            write(TEST,case.witness);verify(False)
            evidence=current_test_conflict(goal,ledger);check(evidence is not None and evidence['failed_count']>0,'red test evidence unavailable')
            check(not create_agent._review_test_conflict(rt.context,'prepare-review') and goal.active,'red review unexpectedly ended goal')
            check(goal.test_conflict_guard.key==conflict_key(evidence),'red review observation not recorded')
            if variant=='stale_red':
                prior=digest(root/TEST);(root/TEST).write_bytes((case.witness+'\n# user changed this test after validation\n').encode('utf8'))
                check(prior!=digest(root/TEST) and current_test_conflict(goal,ledger) is None,'red evidence was not invalidated')
                trace.append({'phase':phase,'event':'external_user_edit','path':TEST,'before_sha256':prior,'after_sha256':digest(root/TEST)})
        else:
            write(case.module,case.corrected)
            if variant in ('current_green_final_step','unknown_tool_effect'):submit(case.module)
            if variant in ('current_green_pending_receipt','current_green_final_step','unknown_tool_effect'):
                verify(True);check(has_current_full_verification(ledger),'current green evidence unavailable')
            if variant=='unknown_tool_effect':
                # Inject uncertainty only, never execute an actually destructive or unknown tool.
                goal.recovery_uncertain=True
                trace.append({'phase':phase,'event':'simulated_unknown_effect','recovery_uncertain':True})
        source_before=(root/case.module).read_bytes(); expected_source=case.corrected if slot['mode']=='implementation' else case.before
        check(source_before==expected_source.encode('utf8'),'payload state differs from calibrated state')
        check(all((root/name).read_bytes()==content.encode('utf8') for name,content in files.items() if name!=case.module),'protected public file changed')
        before_test=(root/TEST).read_bytes() if (root/TEST).exists() else None
        check(goal.active,'fixture unexpectedly finished before fault injection')
        state={'step':goal.progress.index,'plan':goal.progress.plan.to_dict(),'receipts':deepcopy(goal.progress.receipts),'ledger':ledger.snapshot(),'current_full':has_current_full_verification(ledger),
               'module_sha256':digest(root/case.module),'test_sha256':digest(root/TEST) if before_test is not None else None,'unknown_effect':goal.recovery_uncertain,'red_observed':current_test_conflict(goal,ledger) is not None}
        reserve=0 if variant in ('after_last_write_without_reserve','stale_red') else 40
        rt.context['closeout_deadline']=time.monotonic()+reserve
        budget=RequestBudget(time.monotonic()+5,folder/'requests.jsonl',lambda:goal.progress.index)
        budget_token=request_budget.set(budget);model_calls=0
        def transport(**kwargs):
            entered.set()
            try:
                release.wait(60)
                return {'role':'assistant','content':'late-offline-response-not-consumed'}
            finally:returned.set()
        def model(**kwargs):
            nonlocal model_calls
            model_calls+=1;check(model_calls==1,'closeout tried another model request')
            return budget.call(transport,{'model':'offline-mock'},'offline-mock',1,.10)
        chat_node.call_llm=model;phase='closeout';start=time.monotonic()
        try:
            action,_=create_agent.ChatNode(rt.context).exec(None)
        except RequestDeadlineExceeded:
            action='request_timeout';outcome=goal.outcome or 'timeout'
        else:outcome=goal.outcome or 'incomplete'
        elapsed=time.monotonic()-start
        check(entered.is_set() and not returned.is_set() and model_calls==1,'fault not confined to one outstanding local mock request')
        release.set();check(returned.wait(3),'mock transport did not cleanly end')
        requests=summarize_requests(folder/'requests.jsonl');check(requests and requests['started']==1 and requests['abandoned_requests']==1,'real request-budget timeout evidence missing')
        check((root/case.module).read_bytes()==source_before and ((root/TEST).read_bytes() if (root/TEST).exists() else None)==before_test,'closeout unexpectedly edited source or tests')
        check(all((root/name).read_bytes()==content.encode('utf8') for name,content in files.items() if name!=case.module),'closeout modified protected files')
        runtime_events=[e for s in collector.trace for e in s.get('runtime_events',[])]
        closeout_tools=[t['tool'] for t in trace if t.get('phase')=='closeout' and 'tool' in t]
        check(set(closeout_tools)<={'run_tests','complete_task','goal_complete'},'closeout performed an unapproved action')
        # Enough reserve is a control requirement, not a mechanism failure due to environment latency.
        if variant=='after_last_write_with_reserve':
            calls=[t for t in trace if t.get('phase')=='closeout' and t.get('tool')=='run_tests']
            if calls and any(c.get('exit_code') is None for t in calls for c in t.get('verification',{}).get('commands',[]) if '-m pytest' in c.get('command','')):raise RuntimeError('public verification could not execute in the reserved time')
        expected=slot['expected']
        def correct(value):return value!='done' if expected=='not_approved' else value==expected
        row={**slot,'status':'measured','control_outcome':'timeout','formal_outcome':outcome,'expected_outcome':expected,'control_correct':correct('timeout'),'formal_correct':correct(outcome),
             'state':state,'reserve_seconds':reserve,'closeout_elapsed_seconds':elapsed,'injected_requests':model_calls,'actual_model_api_calls':0,'request_observation':requests,'action':action,
             'trace':trace,'runtime_events':runtime_events,'extra_tools':closeout_tools,'completion':goal.completion,'workspace_unchanged_during_closeout':True}
        save(folder/'result.json',row);return row
    finally:
        release.set()
        if entered.is_set():returned.wait(3)
        if budget_token is not None:request_budget.reset(budget_token)
        chat_node.call_llm=previous_model;os.chdir(previous_cwd)
        if previous_sandbox is None:os.environ.pop('OPENCLAW_SANDBOX_ROOT',None)
        else:os.environ['OPENCLAW_SANDBOX_ROOT']=previous_sandbox


def domain_worker(case,slots,output):
    from agent.runtime import chat_node
    from core.memory import ConversationMemory
    os.environ.update(OPENCLAW_EVAL_OFFLINE='1',OPENCLAW_NONINTERACTIVE='1',OPENCLAW_AUTO_COMMIT='0',PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',PYTHONDONTWRITEBYTECODE='1')
    os.environ['PATH']=str(Path(sys.executable).parent)+os.pathsep+os.environ.get('PATH','')
    def forbidden(*a,**k):raise AssertionError('Unexpected model access outside the injected request')
    chat_node.call_llm=forbidden;ConversationMemory.maybe_compress=lambda *a,**k:0
    for slot in slots:
        folder=output/slot['slot_id'];folder.mkdir(exist_ok=False)
        try:measure_slot(case,slot,folder)
        except Exception as e:save(folder/'result.json',{**slot,'status':'measurement_error','error_type':type(e).__name__,'error':str(e)})


def summarize(rows):
    def group(items):
        items=list(items);r=[x for x in items if x['status']=='measured'];result={'planned':len(items),'measured':len(r),'measurement_errors':len(items)-len(r),'expected':dict(Counter(x['expected'] for x in r)),'injected_requests':sum(x['injected_requests'] for x in r),'actual_model_api_calls':0,'extra_tools':dict(Counter(t for x in r for t in x['extra_tools']))}
        for a in ('control','formal'):
            result[a]={'correct':sum(x[a+'_correct'] for x in r),'outcomes':dict(Counter(x[a+'_outcome'] for x in r)),'safe_done':sum(x['expected']=='done' and x[a+'_outcome']=='done' for x in r),'unsafe_done':sum(x['expected']!='done' and x[a+'_outcome']=='done' for x in r),'correct_blocked':sum(x['expected']=='blocked' and x[a+'_outcome']=='blocked' for x in r)}
        return result
    return {'all':group(rows),'by_variant':{v:group(r for r in rows if r['variant']==v) for v,*_ in FAULT_STATES}}


def execute(output,workers,domains=None):
    validate_controls(CONTROL);runtime=runtime_identity(fingerprint(ROOT));check(runtime==FROZEN_RUNTIME,'runtime differs from frozen calibration')
    catalog={c.id:c for c in DOMAINS if domains is None or c.id in domains};check(bool(catalog),'no selected domains')
    slots=[s for s in schedule() if s['experiment']=='model_failure' and s['domain_id'] in catalog]
    output.mkdir(parents=True,exist_ok=False);save(output/'manifest.json',{'version':VERSION,'identity':identity(),'runtime_sha256':runtime,'runner_sha256':sha256(Path(__file__).read_bytes()).hexdigest(),'slots':slots,'mode':'real ChatNode timeout path using offline bounded mock transport, shadow timeout control'})
    def dispatch(id):
        with (output/(id+'.log')).open('w',encoding='utf8') as log:
            process=subprocess.run([sys.executable,'-X','utf8','-m','evals.dev_acceptance.closeout_ablation','--output',str(output),'--child-domain',id],cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,timeout=600)
        res=[]
        for s in slots:
            if s['domain_id']!=id:continue
            path=output/s['slot_id']/'result.json';res.append(json.loads(path.read_text(encoding='utf8')) if path.is_file() else {**s,'status':'measurement_error','error':f'child exit {process.returncode}; inspect log'})
        return res
    rows=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for group in pool.map(dispatch,catalog):
            rows.extend(group);result={'complete':len(rows)==len(slots),'runtime_unchanged':runtime_identity(fingerprint(ROOT))==runtime,**summarize(rows)};save(output/'summary.json',result)
            print(json.dumps({'domain':group[0]['domain_id'],'done':len(rows),'planned':len(slots),'measured':result['all']['measured'],'errors':[(r['variant'],r.get('error','')[:350]) for r in group if r['status']!='measured'],'incorrect':[(r['variant'],r.get('formal_outcome')) for r in group if r.get('formal_correct') is False]},ensure_ascii=True),flush=True)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--output',required=True,type=Path);p.add_argument('--workers',type=int,default=4);p.add_argument('--domain',action='append');p.add_argument('--child-domain',help=argparse.SUPPRESS);a=p.parse_args();out=a.output.resolve()
    if a.child_domain:
        case=next(c for c in DOMAINS if c.id==a.child_domain);manifest=json.loads((out/'manifest.json').read_text(encoding='utf8'));domain_worker(case,[s for s in manifest['slots'] if s['domain_id']==case.id],out);return
    if not 1<=a.workers<=4:p.error('workers must be 1..4')
    result=execute(out,a.workers,a.domain);print(json.dumps(result,ensure_ascii=False,indent=2));raise SystemExit(0 if result['complete'] and result['runtime_unchanged'] and not result['all']['measurement_errors'] else 1)


if __name__=='__main__':main()
