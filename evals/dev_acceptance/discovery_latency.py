"""Read-only request-level latency localization for archived discovery runs.

Unfinished requests are counted separately (right-censored); they are never
assigned a duration or attributed to the provider without server evidence.
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from hashlib import sha256

from evals.experiment_metrics import distribution, read_json


def requests(path, tasks):
    if not path.is_file():return [],['missing_request_log']
    starts={};ends={};issues=[]
    for n,line in enumerate(path.read_text(encoding='utf8').splitlines(),1):
        try:event=json.loads(line)
        except ValueError:issues.append(f'invalid_json_line:{n}');continue
        if not isinstance(event,dict):issues.append(f'invalid_event:{n}');continue
        kind=event.get('event')
        if kind not in ('request_start','request_end'):continue
        id=event.get('request_id')
        if type(id) is not int:issues.append(f'invalid_request_id:{n}');continue
        target=starts if kind=='request_start' else ends
        if id in target:issues.append(f'duplicate_{kind}:{id}');continue
        target[id]=event
    rows=[]
    for id,start in sorted(starts.items()):
        end=ends.get(id);step=start.get('step');phase=start.get('phase')
        workflow=tasks[step].get('workflow') if phase=='execution' and type(step) is int and 0<=step<len(tasks) else None
        seconds=(end or {}).get('elapsed_seconds')
        if end and (type(seconds) not in (int,float) or seconds<0):issues.append(f'invalid_duration:{id}');seconds=None
        rows.append({'request_id':id,'phase':phase,'plan_step':step,'workflow':workflow,'attempt':start.get('attempt'),
            'remaining_seconds':start.get('remaining_seconds'),'timeout_seconds':start.get('timeout_seconds'),
            'status':end.get('outcome','unknown') if end else 'unfinished','error_type':(end or {}).get('error_type'),
            'elapsed_seconds':seconds,'input_tokens':(end or {}).get('input_tokens')})
    issues.extend(f'end_without_start:{id}' for id in sorted(ends.keys()-starts.keys()))
    return rows,issues


def summarize(rows,threshold):
    ended=[r for r in rows if r['status']!='unfinished'];observed=[r['elapsed_seconds'] for r in ended if r['elapsed_seconds'] is not None]
    return {'started':len(rows),'ended':len(ended),'unfinished':len(rows)-len(ended),'latency':distribution(observed),
            'long_completed':sum(s>=threshold for s in observed),'errors':dict(Counter(r['error_type'] for r in ended if r['error_type']))}


def analyze(report,threshold=120):
    data=json.loads(report.read_text(encoding='utf8'));rows=[];attempts=[];groups=defaultdict(list)
    logs_root=report.parent
    # Rescoring deliberately does not copy request logs. Verify its reference
    # to the original measurement rather than interpreting missing logs as zero.
    if data.get('source_report'):
        original=Path(data['source_report'])
        if not original.is_file() or sha256(original.read_bytes()).hexdigest()!=data.get('source_report_sha256'):
            raise ValueError('rescored report lacks its matching original measurement')
        logs_root=original.parent
    for item in data['rows']:
        folder=logs_root/item['directory'];route=read_json(folder/'route.json',{}) or {}
        spec=(route.get('decision') or {}).get('spec') or {};tasks=(spec.get('plan') or {}).get('tasks') or []
        req,issues=requests(folder/'requests.jsonl',tasks)
        for row in req:
            context={**row,'id':item['id'],'repeat_index':item['repeat_index'],'task_outcome':item['agent'].get('outcome')}
            rows.append(context);groups[(row['phase'] or 'unknown',row['workflow'] or 'unbound')].append(context)
        notable=[r for r in req if r['status']=='unfinished' or r['error_type']=='APITimeoutError' or r['elapsed_seconds'] is not None and r['elapsed_seconds']>=threshold]
        completed=(item['agent'].get('plan_progress') or {}).get('completed')
        attempts.append({'id':item['id'],'repeat_index':item['repeat_index'],'outcome':item['agent'].get('outcome'),'wall_seconds':item.get('agent_wall_seconds'),
            'completed_steps':completed,'changed':(item.get('grade') or {}).get('changed'),'issues':issues,
            **summarize(req,threshold),'notable_requests':notable})
    return {'source_report':str(report),'source_sha256':sha256(report.read_bytes()).hexdigest(),'logs_root':str(logs_root),'complete':data.get('complete'),
            'threshold_seconds':threshold,'attempts':attempts,'overall':summarize(rows,threshold),
            'by_phase_workflow':{f'{phase}:{workflow}':summarize(group,threshold) for (phase,workflow),group in sorted(groups.items())},
            'log_issue_attempts':sum(bool(a['issues']) for a in attempts)}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--report',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--threshold',type=float,default=120);a=p.parse_args()
    if a.threshold<=0:p.error('threshold must be positive')
    r=analyze(a.report,a.threshold);a.output.parent.mkdir(parents=True,exist_ok=True)
    with a.output.open('x',encoding='utf8') as f:json.dump(r,f,ensure_ascii=False,indent=2)
    print(json.dumps(r['overall'],ensure_ascii=False))


if __name__=='__main__':main()
