"""Observe plans, registrations and delivery for discovery-specialized-v1.

This is controller-only; the worker receives no private stage labels. The old
structured-v1 rubric is deliberately not changed to preserve archived scores.
"""
from .discovery_eval import canonical_path, trace_registrations, _chain
from .structured_route_contract import is_mutating, plan_tasks
from .discovery_specialized_grader import registration_errors, VERSION

RUBRIC_REVISION=2  # Normalize runtime receipt paths independently of host OS.


def route_check(case,spec):
    tasks=plan_tasks(spec);errors=[];mapped=[];stage_index=0;previous=None
    if spec.get('write_scope')!=[]:errors.append('unexpected_static_write_scope')
    if spec.get('acceptance')!='tests':errors.append('wrong_acceptance')
    if not tasks or tasks[-1].get('workflow')!='verification':errors.append('missing_final_verification')
    if '.' not in spec.get('read_scope',[]):errors.append('missing_discovery_read_scope')
    discovery={i for i,t in enumerate(tasks) if t.get('workflow')=='discovery'};used=set()
    def ancestors(j):
        result=set();pending=list(tasks[j].get('depends_on') or ())
        while pending:
            k=pending.pop()
            if type(k) is not int or not 0<=k<j or k in result:continue
            result.add(k);pending.extend(tasks[k].get('depends_on') or ())
        return result
    for i,t in enumerate(tasks):
        if not is_mutating(t):continue
        flow=t.get('workflow');operation=t.get('operation')
        # Consecutive test steps may split one logical test requirement over
        # different files. Do not confuse such a split with an extra requirement.
        if (previous is not None and flow=='test_generation' and
                case.stages[previous].workflow=='test_generation' and
                (stage_index>=len(case.stages) or case.stages[stage_index].workflow!='test_generation')):
            index=previous
        else:
            index=stage_index;stage_index+=1
        if index>=len(case.stages):errors.append('unexpected_mutating_step');continue
        expected=case.stages[index];previous=index
        if (flow,operation)!=(expected.workflow,expected.operation):errors.append('wrong_mutating_sequence')
        if t.get('target_file'):errors.append('unexpected_bound_destination')
        if i-1 not in discovery:errors.append('missing_discovery_predecessor');continue
        d=tasks[i-1];used.add(i-1)
        if d.get('operation')!='read' or is_mutating(d):errors.append('discovery_mutates')
        if i-1 not in (t.get('depends_on') or ()):errors.append('missing_discovery_dependency')
        # Prior stage must be completed before the next discovery, transitively.
        if mapped and mapped[-1]['next_step_id'] not in ancestors(i-1):errors.append('missing_previous_stage_dependency')
        hint=d.get('target_file') or ''
        if hint and (expected.workflow!='test_generation' or hint!=expected.subject or hint not in case.public_files()):
            errors.append('unexpected_discovery_subject')
        if expected.workflow=='test_generation':
            subjects=t.get('test_subjects') or []
            files={s.get('file') for s in subjects if s.get('file')}
            if files-{expected.subject} or (expected.named_subject and files!={expected.subject}):errors.append('wrong_test_subject')
            # A dynamically located subject need not be bound before ReAct.
            associated={x['next_step_id'] for x in mapped if expected.subject in case.stages[x['stage_index']].paths}
            links={j for s in subjects for j in s.get('related_steps',[])}
            if links-associated:errors.append('wrong_test_relation')
        mapped.append({'step_id':i-1,'next_step_id':i,'stage_index':index,'hint':hint})
    if stage_index!=len(case.stages):errors.append('wrong_mutating_sequence')
    if discovery-used:errors.append('orphan_discovery')
    if not mapped:errors.append('missing_required_discovery')
    if mapped and tasks[-1].get('workflow')=='verification' and mapped[-1]['next_step_id'] not in ancestors(len(tasks)-1):
        errors.append('missing_final_verification_dependency')
    return {'matches':not errors,'errors':sorted(set(errors)),'steps':mapped}


def score(case,route,agent,trace,grade):
    decision=(route or {}).get('decision') or {};kind=decision.get('kind');spec=decision.get('spec')
    result={'version':VERSION,'rubric_revision':RUBRIC_REVISION,'applicable':True,'route_match':None if not kind else False,'route_passed':None if not kind else False,
            'registration_passed':None,'delivery_passed':None,'end_to_end_passed':None if not kind else False,
            'steps':[],'route_errors':[],'status':'no_goal' if kind else 'route_unobserved'}
    if kind!='goal' or not isinstance(spec,dict):return result
    checked=route_check(case,spec);result.update(route_match=checked['matches'],route_passed=checked['matches'],
                    route_errors=[{'code':e} for e in checked['errors']],route_diagnostics=checked)
    if not checked['matches']:
        result['status']='route_invalid';return result
    progress=(agent or {}).get('plan_progress')
    if not isinstance(progress,dict):
        result.update(status='progress_unavailable',end_to_end_passed=None);return result
    receipts=progress.get('receipts') or {};observed=isinstance(trace,list);baseline=case.public_files()
    ids={r['step_id'] for r in checked['steps']}
    accepted,attempted=trace_registrations(trace,spec.get('workspace_root'),ids) if observed else ({i:[] for i in ids},{i:[] for i in ids})
    registered=set();audited=(grade or {}).get('changed');audited=set(audited) if isinstance(audited,list) else None
    for item in checked['steps']:
        i=item['step_id'];stage=case.stages[item['stage_index']];receipt=receipts.get(str(i));following=receipts.get(str(i+1))
        required=set(stage.paths);required.update([stage.subject] if stage.subject else []);required.update([item['hint']] if item['hint'] else [])
        dirs={stage.new_root} if stage.new_root else set()
        attempts=attempted[i];errors=[];delivery_errors=[]
        valid_proposals=[not registration_errors(stage,a['write_paths'],baseline,registered) for a in attempts]
        row={**item,'workflow':stage.workflow,'required_reads':sorted(required),'required_dirs':sorted(dirs),
             'attempts':len(attempts) if observed else None,'rejected_attempts':sum(not a['accepted'] for a in attempts) if observed else None,
             'invalid_proposals':sum(not v for v in valid_proposals) if observed else None,
             'first_proposal_target_correct':valid_proposals[0] if valid_proposals else None,
             'first_attempt_accepted':attempts[0]['accepted'] if attempts else None,
             'errors':errors,'delivery_errors':delivery_errors,'registration_passed':False,'delivery_passed':None}
        if not isinstance(receipt,dict):
            errors.append('missing_discovery_receipt')
            if not observed and (agent or {}).get('outcome') in ('interrupted','worker_error',None):row['registration_passed']=None
            result['steps'].append(row);continue
        paths=receipt.get('write_paths');row['registered_paths']=paths
        errors.extend(registration_errors(stage,paths,baseline,registered))
        if receipt.get('step_id')!=i or receipt.get('workflow')!='discovery':errors.append('invalid_receipt_identity')
        if not isinstance(receipt.get('evidence'),str) or not receipt['evidence'].strip():errors.append('missing_receipt_evidence')
        reads=receipt.get('inspected');listed=receipt.get('inspected_dirs') or []
        if not isinstance(reads,list) or any(canonical_path(p) is None for p in reads) or not required<=set(reads):errors.append('missing_required_receipt_read')
        if not isinstance(listed,list) or any(not isinstance(p,str) for p in listed) or not dirs<=set(listed):errors.append('missing_required_receipt_directory')
        if observed:
            matches=[e for e in accepted[i] if e['receipt']==receipt]
            if not matches:errors.append('receipt_not_observed_in_trace')
            elif not any(required<=set(e['reads']) and dirs<=set(e['dirs']) for e in matches):errors.append('missing_successful_read_or_ls_before_receipt')
            row['trace_reads']=matches[-1]['reads'] if matches else []
            row['trace_dirs']=matches[-1]['dirs'] if matches else []
        row['registration_passed']=False if errors else True if observed else None
        if row['registration_passed'] is True:
            registered.update(paths)
            changed=following.get('changed_artifacts') or [] if isinstance(following,dict) else []
            # Runtime digests are keyed with native Path strings (backslashes
            # on Windows), while discovery registrations and the audit are POSIX.
            delivered=[p.replace('\\','/') for p in changed] if isinstance(changed,list) and all(isinstance(p,str) for p in changed) else []
            row['delivered_paths']=delivered
            if not isinstance(following,dict) or following.get('step_id')!=i+1 or following.get('workflow')!=stage.workflow or any(canonical_path(p) is None for p in delivered) or set(delivered)!=set(paths):
                delivery_errors.append('delivery_does_not_match_registration')
            if audited is not None and not set(paths)<=audited:delivery_errors.append('registered_change_missing_from_independent_audit')
            row['delivery_passed']=False if delivery_errors else True if audited is not None else None
        result['steps'].append(row)
    registration=_chain([r['registration_passed'] for r in result['steps']]);delivery=_chain([r['delivery_passed'] for r in result['steps']])
    if registration is True and audited is not None and registered!=audited:
        result['unregistered_changes']=sorted(audited-registered);delivery=False
    end=_chain([registration,delivery]);result.update(registration_passed=registration,delivery_passed=delivery,end_to_end_passed=end,
                    status='passed' if end is True else 'failed' if end is False else 'unknown_evidence')
    return result


def synthetic_evidence(case,patch,root='D:/example/workspace'):
    """Build explicitly synthetic positive controls, never reported as Agent runs."""
    tasks=[];receipts={};calls=[];changed=set(dict(patch));baseline=case.public_files()
    from .discovery_specialized_grader import module_path,test_path
    for stage in case.stages:
        i=len(tasks);hint=stage.subject if stage.named_subject else ''
        tasks.append({'workflow':'discovery','operation':'read','target_file':hint,'depends_on':[i-1] if i else []})
        task={'workflow':stage.workflow,'operation':stage.operation,'target_file':'','depends_on':[i]}
        if stage.workflow=='test_generation':task['test_subjects']=[{'file':hint}]
        tasks.append(task)
        paths=list(stage.paths) if stage.paths else sorted(p for p in changed if module_path(p,baseline,stage.new_root)) if stage.new_root else sorted(p for p in changed if test_path(p,baseline))
        reads=sorted({*stage.paths,*([stage.subject] if stage.subject else [])});dirs=[stage.new_root] if stage.new_root else []
        for p in reads:calls.append({'name':'read','arguments':{'path':p},'is_error':False,'exists':True})
        for p in dirs:calls.append({'name':'ls','arguments':{'path':p},'is_error':False})
        receipt={'step_id':i,'workflow':'discovery','write_paths':paths,'inspected':reads,'inspected_dirs':dirs,'evidence':'Synthetic control.'}
        delivered={'step_id':i+1,'workflow':stage.workflow,'changed_artifacts':paths}
        receipts[str(i)]=receipt;receipts[str(i+1)]=delivered
        calls.extend([{'name':'complete_task','arguments':{'step_id':i,'write_paths':paths},'is_error':False,'step_receipt':receipt},
                      {'name':'complete_task','arguments':{'step_id':i+1},'is_error':False,'step_receipt':delivered}])
    tasks.append({'workflow':'verification','operation':'run','target_file':'','depends_on':[len(tasks)-1]})
    route={'decision':{'kind':'goal','spec':{'workspace_root':root,'write_scope':[],'read_scope':['.'],'acceptance':'tests','plan':{'tasks':tasks}}}}
    return route,{'outcome':'done','plan_progress':{'receipts':receipts}},[{'tool_calls':calls}],{'changed':sorted(changed)}
