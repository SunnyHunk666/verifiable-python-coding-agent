"""Controller-only independent discovery evaluation; never used to pick paths.

Public route checks validate the shape of the plan. Private case expectations
validate the eventual registration and execution using actual tool evidence.
Archived runs are rescored into a separate, versioned report without API calls.
"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path, PurePosixPath, PureWindowsPath
import json
from hashlib import sha256

from evals.experiment_metrics import ratio, read_json
from .structured_route_contract import route_diagnostics, plan_tasks, ROUTE_RUBRIC_VERSION
from .structured_grader import public_files

DISCOVERY_EVAL_VERSION=1


def canonical_path(value):
    if not isinstance(value,str) or not value or '\\' in value or PureWindowsPath(value).anchor or ':' in value:
        return None
    p=PurePosixPath(value)
    if p.is_absolute() or p.as_posix()!=value or value=='.' or '..' in p.parts or '\x00' in value:
        return None
    return value


def read_path(arguments, root):
    """Normalize a trace argument, not a potentially changed archived file."""
    if isinstance(arguments,str):
        try:arguments=json.loads(arguments)
        except ValueError:return None
    if not isinstance(arguments,dict) or not isinstance(arguments.get('path'),str):return None
    raw=arguments['path'].replace('\\','/');cwd=arguments.get('cwd') or ''
    if not isinstance(cwd,str):return None
    cwd=cwd.replace('\\','/');root=str(root or '').replace('\\','/')
    flavor=PureWindowsPath if PureWindowsPath(root).drive else PurePosixPath
    base=flavor(root);p=flavor(raw)
    if '..' in p.parts:return None
    if not p.is_absolute():
        if p.anchor:return None
        working=flavor(cwd) if cwd else base
        if '..' in working.parts:return None
        if not working.is_absolute():working=base/working
        p=working/p
    try:relative=p.relative_to(base).as_posix()
    except ValueError:return None
    return canonical_path(relative)


def _args(value):
    if isinstance(value,str):
        try:value=json.loads(value)
        except ValueError:return {}
    return value if isinstance(value,dict) else {}


def trace_registrations(trace, root, discovery_ids):
    """Collect actual successful reads before each accepted receipt.

    An accepted step is a boundary. Failed submissions do not erase evidence;
    idempotent repeats of an identical receipt do not manufacture new reads.
    """
    accepted={i:[] for i in discovery_ids};attempts={i:[] for i in discovery_ids}
    reads=set();dirs=set();receipts_seen={}
    for step in trace:
        if not isinstance(step,dict):continue
        events=list(step.get('tool_calls',[]) or [])
        # Later versions record deterministic receipt operations separately.
        events.extend({'name':e.get('tool'),'arguments':{},'is_error':e.get('is_error'),
                       'step_receipt':e.get('step_receipt'),'step_rejection':e.get('step_rejection')}
                      for e in step.get('runtime_events',[]) if e.get('kind')=='model_failure_closeout_tool')
        for tool in events:
            reopened=tool.get('reopened_step')
            if type(reopened) is int:
                reads.clear();dirs.clear()
                receipts_seen={k:v for k,v in receipts_seen.items() if type(v) is not int or v<reopened}
                for rid in discovery_ids:
                    if rid>=reopened:accepted[rid].clear()
            if tool.get('name')=='read' and tool.get('is_error') is False and tool.get('exists') is not False:
                if path:=read_path(tool.get('arguments'),root):reads.add(path)
            if tool.get('name')=='ls' and tool.get('is_error') is False:
                args=_args(tool.get('arguments'))
                if path:=read_path(args,root):dirs.add(path)
                elif args.get('path') in ('.',root) and not args.get('cwd'):dirs.add('.')
            if tool.get('name')!='complete_task':continue
            receipt=tool.get('step_receipt');args=_args(tool.get('arguments'))
            index=args.get('step_id',receipt.get('step_id') if isinstance(receipt,dict) else None)
            if type(index) is int and index in discovery_ids:
                passed=isinstance(receipt,dict) and receipt.get('workflow')=='discovery' and receipt.get('step_id')==index and not tool.get('is_error')
                attempts[index].append({'accepted':passed,'write_paths':args.get('write_paths',receipt.get('write_paths') if isinstance(receipt,dict) else None)})
            if not isinstance(receipt,dict) or tool.get('is_error'):continue
            key=json.dumps(receipt,sort_keys=True,ensure_ascii=True)
            if key in receipts_seen:continue
            rid=receipt.get('step_id');receipts_seen[key]=rid
            if rid in discovery_ids and receipt.get('workflow')=='discovery':accepted[rid].append({'receipt':receipt,'reads':sorted(reads),'dirs':sorted(dirs)})
            reads.clear();dirs.clear()
    return accepted,attempts


def target_errors(s,flow,paths,baseline,prior_paths=()):
    if not isinstance(paths,list) or not paths or any(canonical_path(p) is None for p in paths):return ['invalid_or_missing_write_paths']
    if len(paths)!=len(set(paths)):return ['duplicate_write_paths']
    errors=[];names=set(paths)
    if names.intersection(prior_paths):errors.append('reused_discovery_destination')
    if flow in ('bugfix','feature'):
        if names!=set(s.implementations):errors.append('wrong_implementation_location')
    elif flow=='test_generation':
        # No exact test filename requirement: any new permitted tests/ file
        # is accepted. This matches the public independent grader policy.
        if any(p in baseline or not p.startswith('tests/') or not PurePosixPath(p).name.startswith('test_')
               or PurePosixPath(p).suffix!='.py' for p in names):errors.append('invalid_test_destination')
    else:errors.append('unsupported_discovery_workflow')
    return errors


def _chain(values):
    if any(v is False for v in values):return False
    if any(v is None for v in values):return None
    return all(values)


def score_discovery(s, route, agent, trace, grade):
    contract=s.route_contract();applicable=any(not x['target'] for x in contract['steps'])
    route=route or {};decision=route.get('decision') or {};kind=decision.get('kind')
    spec=decision.get('spec') if kind=='goal' else None
    baseline=set(public_files(s))
    result={'version':DISCOVERY_EVAL_VERSION,'route_rubric_version':ROUTE_RUBRIC_VERSION,'applicable':applicable,
            'route_match':False if kind else None,'route_passed':False if kind else None,'registration_passed':None,
            'delivery_passed':None,'end_to_end_passed':False if applicable and kind else None,'steps':[],
            'route_errors':[],'status':'no_goal' if kind else 'route_unobserved'}
    if not isinstance(spec,dict):return result
    checked=route_diagnostics(spec,contract);d=checked['discovery'];tasks=plan_tasks(spec)
    route_errors=list(d['errors'])
    for detail in d['steps']:
        target=detail['target_file'];i=detail['step_id']
        # A named hint must be present in the original public workspace, or
        # be an explicitly created earlier target. Never look at final files
        # to validate the original route.
        created={t.get('target_file') for t in tasks[:i] if t.get('workflow')=='feature' and t.get('operation')=='create'}
        if target and target not in baseline and target not in created:
            route_errors.append({'step_id':i,'code':'discovery_subject_not_public_file'})
    result.update(route_passed=not route_errors,route_match=checked['matches'] and not route_errors,route_errors=route_errors,
                  route_diagnostics=checked,status='not_applicable' if not applicable else 'route_invalid' if not checked['matches'] or route_errors else 'pending')
    if not applicable:return result
    if not result['route_match']:
        result['end_to_end_passed']=False
        return result
    progress=(agent or {}).get('plan_progress')
    trace_available=isinstance(trace,list)
    if not isinstance(progress,dict):
        result.update(status='progress_unavailable',end_to_end_passed=None);return result
    receipts=progress.get('receipts') or {}
    ids={e['step_id'] for e in d['steps']}
    accepted,proposed=trace_registrations(trace,spec.get('workspace_root'),ids) if trace_available else ({i:[] for i in ids},{i:[] for i in ids})
    registered=set()
    for item in d['steps']:
        i=item['step_id'];following=tasks[i+1];flow=following.get('workflow');receipt=receipts.get(str(i));requirements=set()
        if flow in ('bugfix','feature'):requirements.update(s.implementations if flow=='bugfix' or following.get('operation')=='modify' else ())
        if flow=='test_generation':requirements.add(s.case.module)
        if item['target_file']:requirements.add(item['target_file'])
        row={'step_id':i,'next_step_id':i+1,'workflow':flow,'required_reads':sorted(requirements),
             'registration_passed':False,'delivery_passed':None,'errors':[],'delivery_errors':[],
             'attempts':len(proposed[i]) if trace_available else None,
             'rejected_attempts':sum(not a['accepted'] for a in proposed[i]) if trace_available else None,
             'invalid_proposals':sum(bool(target_errors(s,flow,a['write_paths'],baseline,registered)) for a in proposed[i]) if trace_available else None}
        if not isinstance(receipt,dict):
            row['errors'].append('missing_discovery_receipt')
            if not trace_available and (agent or {}).get('outcome') in ('interrupted','worker_error',None):row['registration_passed']=None
            result['steps'].append(row);continue
        paths=receipt.get('write_paths');row['registered_paths']=paths
        row['errors'].extend(target_errors(s,flow,paths,baseline,registered))
        if receipt.get('workflow')!='discovery' or receipt.get('step_id')!=i:row['errors'].append('invalid_receipt_identity')
        if not isinstance(receipt.get('evidence'),str) or not receipt['evidence'].strip():row['errors'].append('missing_receipt_evidence')
        inspected=receipt.get('inspected');row['receipt_reads']=inspected
        if not isinstance(inspected,list) or any(canonical_path(x) is None for x in inspected) or not requirements<=set(inspected):row['errors'].append('missing_required_receipt_read')
        required_dirs={PurePosixPath(p).parent.as_posix() for p in paths} if flow=='feature' and following.get('operation')=='create' and isinstance(paths,list) and all(canonical_path(p) for p in paths) else set()
        if required_dirs and not required_dirs<=set(receipt.get('inspected_dirs') or ()):row['errors'].append('missing_required_receipt_directory')
        if trace_available:
            matched=[e for e in accepted[i] if e['receipt']==receipt]
            if not matched:row['errors'].append('receipt_not_observed_in_trace')
            elif not any(requirements<=set(e['reads']) and required_dirs<=set(e['dirs']) for e in matched):row['errors'].append('missing_successful_read_or_ls_before_receipt')
            row['trace_reads']=matched[-1]['reads'] if matched else []
        row['registration_passed']=False if row['errors'] else True if trace_available else None
        if row['registration_passed'] is True:
            registered.update(paths)
            delivered=receipts.get(str(i+1))
            if not isinstance(delivered,dict):
                row['delivery_passed']=False;row['delivery_errors'].append('registered_target_not_delivered')
            else:
                changed=delivered.get('changed_artifacts') or [];changed={str(x).replace('\\','/') for x in changed}
                row['delivered_paths']=sorted(changed)
                if delivered.get('workflow')!=flow or delivered.get('step_id')!=i+1 or not changed or changed!=set(paths):
                    row['delivery_errors'].append('delivery_does_not_match_registration')
                external=(grade or {}).get('changed')
                if isinstance(external,list) and not set(paths)<=set(external):row['delivery_errors'].append('registered_change_missing_from_independent_audit')
                row['delivery_passed']=False if row['delivery_errors'] else True if isinstance(external,list) else None
        result['steps'].append(row)
    result['registration_passed']=_chain([r['registration_passed'] for r in result['steps']])
    result['delivery_passed']=_chain([r['delivery_passed'] for r in result['steps']])
    result['end_to_end_passed']=_chain([result['route_match'],result['registration_passed'],result['delivery_passed']])
    result['status']='passed' if result['end_to_end_passed'] is True else 'failed' if result['end_to_end_passed'] is False else 'unknown_evidence'
    return result


def summarize_discovery(rows):
    scores=[r['discovery'] for r in rows if isinstance(r.get('discovery'),dict)]
    relevant=[s for s in scores if s['applicable']]
    def metric(name,subset):
        known=[s[name] for s in subset if type(s.get(name)) is bool]
        return {**ratio(sum(known),len(known)),'unknown':len(subset)-len(known)}
    route_valid=[s for s in relevant if s['route_match'] is True]
    steps=[x for s in relevant for x in s['steps']]
    return {'version':DISCOVERY_EVAL_VERSION,'applicable_attempts':len(relevant),'unscored_attempts':len(rows)-len(scores),
            'route_match':metric('route_match',relevant),'registration_given_valid_route':metric('registration_passed',route_valid),
            'delivery_link':metric('delivery_passed',[s for s in route_valid if s['registration_passed'] is True]),
            'end_to_end':metric('end_to_end_passed',relevant),
            'statuses':dict(Counter(s['status'] for s in relevant)),
            'route_errors':dict(Counter(e['code'] for s in relevant for e in s['route_errors'])),
            'registration_errors':dict(Counter(e for x in steps for e in x['errors'])),
            'delivery_errors':dict(Counter(e for x in steps for e in x['delivery_errors'])),
            'registration_attempts_observed':sum(x['attempts'] or 0 for x in steps),
            'rejected_registration_attempts':sum(x['rejected_attempts'] or 0 for x in steps),
            'invalid_registration_target_proposals':sum(x['invalid_proposals'] or 0 for x in steps),
            'proposal_scope':'Observed discovery steps with a valid route; rejected proposals may later be corrected.'}


def replay(path):
    from .structured_cases import SCENARIOS
    from .structured_benchmark import identity
    by_id={s.id:s for s in SCENARIOS};original=json.loads(path.read_text(encoding='utf-8'));rows=[]
    historical=original.get('manifest',{}).get('suite_identity',{})
    current=identity()
    if historical.get('suite')!=current['suite'] or historical.get('dataset_sha256')!=current['dataset_sha256']:
        raise ValueError('archive uses a different or unrecorded dataset identity')
    for row in original['rows']:
        s=by_id[row['id']];directory=row.get('directory',row['id'])
        if canonical_path(directory) is None:raise ValueError('invalid attempt directory')
        folder=(path.parent/directory).resolve()
        if not folder.is_relative_to(path.parent.resolve()):raise ValueError('attempt directory escapes report')
        route=read_json(folder/'route.json') or {};trace=read_json(folder/'trace.json')
        score=score_discovery(s,route,row.get('agent'),trace,row.get('grade'))
        rows.append({'id':s.id,'repeat_index':row.get('repeat_index',1),'directory':row.get('directory',s.id),
                     'previous_route_match':row.get('route',{}).get('matches'),'rescored_route_match':score['route_match'],
                     'previous_artifact_passed':row.get('artifact_passed'),'previous_workflow_done':row.get('workflow_done'),
                     'discovery':score})
    known=[r for r in rows if type(r['rescored_route_match']) is bool]
    return {'mode':'offline_rescore','source_report':str(path),'source_report_sha256':sha256(path.read_bytes()).hexdigest(),
            'source_complete':original.get('complete'),'route_rubric_version':ROUTE_RUBRIC_VERSION,
            'revised_route_match':ratio(sum(r['rescored_route_match'] for r in known),len(known)),
            'route_changes':[{'id':r['id'],'repeat_index':r['repeat_index'],'before':r['previous_route_match'],'after':r['rescored_route_match']} for r in rows if r['previous_route_match']!=r['rescored_route_match']],
            'discovery_summary':summarize_discovery(rows),'rows':rows}


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--replay',required=True,type=Path);parser.add_argument('--output',required=True,type=Path);args=parser.parse_args()
    report=replay(args.replay);args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open('x',encoding='utf-8') as out:json.dump(report,out,ensure_ascii=False,indent=2)
    print(json.dumps({'route':report['revised_route_match'],'discovery':report['discovery_summary'],'changes':report['route_changes']},ensure_ascii=True))


if __name__=='__main__':main()
