"""Independent per-active-step efficiency observations and repeated-run stability.

A read outside the required set is auxiliary, not necessarily useless (e.g.
reading an entrypoint). Only explicit legacy/examples decoys are counted as
known distractors. Timing is exact only for fully observed stage visits.
"""
from collections import Counter
import json
import math
from pathlib import PurePosixPath
from statistics import mean

from evals.experiment_metrics import distribution, ratio
from .discovery_eval import read_path
from .discovery_specialized_grader import registration_errors
from .structured_repeat import classify, eligible, joint


def load_events(path):
    if not path.is_file():return None
    rows=[]
    try:
        for raw in path.read_text(encoding='utf-8').splitlines():
            try:row=json.loads(raw)
            except ValueError:continue  # hard-killed worker may leave final partial record
            if isinstance(row,dict):rows.append(row)
    except OSError:return None
    return rows


def number(v):return type(v) in (int,float) and math.isfinite(v)


def stage_efficiency(case,route,discovery,events):
    if discovery.get('route_match') is not True:return {'status':'route_not_valid','steps':[]}
    mapped=(discovery.get('route_diagnostics') or {}).get('steps',[])
    if not isinstance(events,list):return {'status':'telemetry_unavailable','steps':[]}
    root=((route or {}).get('decision') or {}).get('spec',{}).get('workspace_root')
    score_by_id={r['step_id']:r for r in discovery.get('steps',[])};baseline=case.public_files()
    stages={r['step_id']:r for r in mapped};visits={i:[] for i in stages};tools={i:[] for i in stages}
    active=None;entered=None;last=None;started=False;ended=False;consistent=True;visit_exact=False;non_discovery_transitions=0
    for e in events:
        ts=e.get('monotonic_seconds')
        if not number(ts) or (last is not None and ts<last):consistent=False;visit_exact=False;continue
        previous_time=last
        last=ts
        event=e.get('event')
        if event=='execution_start':
            if started:consistent=False
            started=True;active=e.get('step');entered=ts;visit_exact=True
        elif event=='tool_end':
            before=e.get('step_before');after=e.get('step_after')
            if type(before) is int and before in tools:tools[before].append(e)
            if before!=active:
                # Automatic verification can advance a non-discovery step
                # outside a tool call. It cannot invalidate a prior, fully
                # observed discovery visit. Gaps touching discovery alone
                # make the corresponding visit's duration unknown.
                if active in visits or before in visits:
                    consistent=False
                    if active in visits and number(entered):
                        visits[active].append({'seconds':max(0.,(previous_time if number(previous_time) else entered)-entered),
                                               'accepted':False,'closed':False,'exact':False})
                else:non_discovery_transitions+=1
                active=before
                tool_start=e.get('started_monotonic_seconds')
                entered=tool_start if number(tool_start) and tool_start<=ts else ts
                visit_exact=False
            if before!=after:
                if active in visits and number(entered):
                    accepted=(e.get('name')=='complete_task' and not e.get('is_error') and e.get('receipt_step')==active and e.get('receipt_workflow')=='discovery' and after==active+1)
                    visits[active].append({'seconds':max(0.,ts-entered),'accepted':accepted,'closed':True,'exact':visit_exact})
                active=after;entered=ts;visit_exact=True
        elif event=='execution_end':
            ended=True
            if e.get('step')!=active:
                if active in visits or e.get('step') in visits:
                    consistent=False
                    if active in visits and number(entered):
                        visits[active].append({'seconds':max(0.,(previous_time if number(previous_time) else entered)-entered),
                                               'accepted':False,'closed':False,'exact':False})
                    elif e.get('step') in visits:
                        visits[e['step']].append({'seconds':0.,'accepted':False,'closed':False,'exact':False})
                else:non_discovery_transitions+=1
            elif active in visits and number(entered):visits[active].append({'seconds':max(0.,ts-entered),'accepted':False,'closed':True,'exact':visit_exact})
            active=None;entered=None
    if not ended and active in visits and number(entered) and number(last):
        visits[active].append({'seconds':max(0.,last-entered),'accepted':False,'closed':False,'exact':False})
    rows=[];prior=set()
    for i,mapping in stages.items():
        stage=case.stages[mapping['stage_index']];scored=score_by_id.get(i,{})
        required=set(stage.paths)|({stage.subject} if stage.subject else set())
        if mapping.get('hint'):required.add(mapping['hint'])
        calls=tools[i];observed=bool(visits[i] or calls);paths=[];failed=0;unresolved=0;proposals=[];counts=Counter()
        for call in calls:
            name=call.get('name');counts[name]+=1
            if name=='read':
                if call.get('is_error') is not False:failed+=1;continue
                p=read_path(call.get('arguments'),root)
                if p is None:unresolved+=1
                else:paths.append(p)
            elif name=='complete_task':
                args=call.get('arguments') or {};target_ok=not registration_errors(stage,args.get('write_paths'),baseline,prior)
                accepted=(call.get('receipt_step')==i and call.get('receipt_workflow')=='discovery' and call.get('step_after')==i+1 and call.get('is_error') is False)
                proposals.append({'target_correct':target_ok,'requested_step_correct':args.get('step_id')==i,'accepted':accepted})
        fully_observed=bool(started and visits[i] and all(v['closed'] and v['exact'] for v in visits[i]))
        accepted_visits=sum(v['accepted'] for v in visits[i]);seconds=sum(v['seconds'] for v in visits[i])
        complete=fully_observed and accepted_visits==len(visits[i])
        row={'step_id':i,'stage_index':mapping['stage_index'],'workflow':stage.workflow,'reached':True if observed else False if started and consistent else None,
             'visit_count':len(visits[i]) if observed else None,'timing_complete':complete,'registration_wall_seconds':seconds if complete else None,
             'valid_registration_wall_seconds':seconds if complete and scored.get('registration_passed') is True else None,
             'observed_elapsed_seconds':seconds if observed and started else None,'visits':visits[i],
             'tool_calls':dict(counts),'registration_attempts_in_stage':len(proposals) if observed else None,
             'rejected_registration_attempts_in_stage':sum(not p['accepted'] for p in proposals) if observed else None,
             'invalid_target_proposals_in_stage':sum(not p['target_correct'] for p in proposals) if observed else None,
             'wrong_step_id_proposals':sum(not p['requested_step_correct'] for p in proposals) if observed else None,
             'first_proposal_target_correct':proposals[0]['target_correct'] if proposals else None,
             'first_submission_accepted':proposals[0]['accepted'] if proposals else None,
             'successful_read_calls':len(paths)+unresolved if observed else None,'failed_read_calls':failed if observed else None,
             'read_paths':sorted(set(paths)),'distinct_read_paths':len(set(paths)) if observed else None,
             'required_read_calls':sum(p in required for p in paths) if observed else None,
             'auxiliary_read_calls':sum(p not in required for p in paths) if observed else None,
             'known_distractor_read_calls':sum(p in baseline and PurePosixPath(p).parts[0] in ('legacy','examples') for p in paths) if observed else None,
             'unresolved_successful_read_calls':unresolved if observed else None,
             'directory_list_calls':counts['ls'] if observed else None}
        rows.append(row)
        if scored.get('registration_passed') is True:prior.update(scored.get('registered_paths') or [])
    return {'status':'observed' if started and consistent else 'incomplete_timeline','execution_end_observed':ended,'non_discovery_transitions':non_discovery_transitions,'steps':rows}


def efficiency_summary(rows):
    records=[r.get('efficiency') or {} for r in rows];steps=[s for r in records for s in r.get('steps',[])];reached=[s for s in steps if s['reached'] is True]
    def bool_metric(key):
        known=[s[key] for s in reached if type(s.get(key)) is bool]
        return {**ratio(sum(known),len(known)),'unknown_reached_steps':len(reached)-len(known)}
    def counts(key):
        values=[s[key] for s in reached if type(s.get(key)) is int]
        return {**distribution(values),'mean':mean(values) if values else None,'unknown_reached_steps':len(reached)-len(values)}
    return {'attempt_statuses':dict(Counter(r.get('status','unavailable') for r in records)),
            'mapped_steps':len(steps),'reached_steps':len(reached),'not_reached_steps':sum(s['reached'] is False for s in steps),
            'unknown_reach_steps':sum(s['reached'] is None for s in steps),
            'first_proposal_target_correct':bool_metric('first_proposal_target_correct'),'first_submission_accepted':bool_metric('first_submission_accepted'),
            'registration_attempts':counts('registration_attempts_in_stage'),'rejected_registration_attempts':counts('rejected_registration_attempts_in_stage'),
            'invalid_target_proposals':counts('invalid_target_proposals_in_stage'),'wrong_step_id_proposals':counts('wrong_step_id_proposals'),
            'successful_reads':counts('successful_read_calls'),'failed_reads':counts('failed_read_calls'),
            'distinct_read_paths':counts('distinct_read_paths'),'required_reads':counts('required_read_calls'),'auxiliary_reads':counts('auxiliary_read_calls'),
            'known_distractor_reads':counts('known_distractor_read_calls'),'directory_list_calls':counts('directory_list_calls'),
            'registration_wall_seconds':{**distribution(s.get('registration_wall_seconds') for s in reached),
                'incomplete_or_unknown_steps':sum(not s['timing_complete'] for s in reached)},
            'valid_registration_wall_seconds':distribution(s.get('valid_registration_wall_seconds') for s in reached),
            'scope':'Active discovery steps from telemetry, valid routes only. Known distractors are legacy/examples files; auxiliary reads are not necessarily wasted.'}


def stability(rows,cases,repeats):
    by_key={(r['id'],r['repeat_index']):r for r in rows};per=[]
    if len(by_key)!=len(rows):raise ValueError('duplicate repeat slots')
    for c in cases:
        runs=[]
        for i in range(1,repeats+1):
            row=by_key.get((c.id,i));valid=bool(row and eligible(row));d=(row or {}).get('discovery') or {}
            runs.append({'repeat_index':i,'status':'evaluated' if valid else 'ineligible' if row else 'not_run',
                         'route':d.get('route_match') if valid else None,'discovery':d.get('end_to_end_passed') if valid else None,
                         'joint':joint(row) if valid else None,'artifact':row.get('artifact_passed') if valid else None})
        per.append({'id':c.id,'category':c.category,'runs':runs,**{k+'_class':classify([x[k] for x in runs],repeats) for k in ('route','discovery','joint','artifact')}})
    def group(k,items):
        counts=Counter(r[k+'_class'] for r in items);known=len(items)-counts['unknown']
        return {'tasks':len(items),**{s:counts[s] for s in ('stable_success','mixed','stable_failure','unknown')},
                'stable_success_rate':ratio(counts['stable_success'],known)}
    return {'per_task':per,**{k:group(k,per) for k in ('route','discovery','joint','artifact')},
            'by_category':{cat:{k:group(k,[r for r in per if r['category']==cat]) for k in ('route','discovery','joint','artifact')} for cat in sorted({c.category for c in cases})}}
