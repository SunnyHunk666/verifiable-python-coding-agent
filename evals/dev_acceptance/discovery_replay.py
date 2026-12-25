"""Rescore frozen specialized discovery runs from archived evidence, no API."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

from evals.experiment_metrics import read_json
from .discovery_benchmark import identity, summary
from .discovery_cases import DISCOVERY_CASES
from .discovery_eval import canonical_path
from .discovery_specialized_eval import score, RUBRIC_REVISION
from .discovery_efficiency import load_events, stage_efficiency, stability


def replay(path):
    path=path.resolve();original=json.loads(path.read_text(encoding='utf-8'));current=identity()
    manifest=original['manifest'];historical=manifest.get('suite_identity') or {}
    if (historical.get('suite')!=current['suite'] or historical.get('dataset_sha256')!=current['dataset_sha256']):
        raise ValueError('archive dataset is not identical to the current specialized suite')
    config=manifest['configuration'];slots=config['slots'];old_rows=original['rows'];rows=[];changes=[]
    by_id={c.id:c for c in DISCOVERY_CASES};selected=[by_id[k] for k in sorted({s['id'] for s in slots})]
    repeats=max(s['repeat_index'] for s in slots)
    if len(old_rows)>len(slots) or len(slots)!=original['scheduled']:
        raise ValueError('invalid frozen schedule')
    for old,slot in zip(old_rows,slots):
        if any(old.get(k)!=v for k,v in slot.items()) or canonical_path(slot['directory']) is None:
            raise ValueError('archive row does not match its frozen slot')
        folder=(path.parent/slot['directory']).resolve()
        if not folder.is_relative_to(path.parent):raise ValueError('attempt directory escapes archive')
        case=by_id[old['id']];agent=old.get('agent') or {};judged=old.get('grade') or {};route=read_json(folder/'route.json') or {}
        d=score(case,route,agent,read_json(folder/'trace.json'),judged)
        if agent.get('outcome')=='environment_blocked':
            d.update(registration_passed=None,delivery_passed=None,end_to_end_passed=None,status='environment_blocked')
            if d['route_match'] is not True:d.update(route_match=None,route_passed=None)
        eff=stage_efficiency(case,route,d,load_events(folder/'discovery_events.jsonl'))
        before=old.get('discovery') or {};keys=('route_match','registration_passed','delivery_passed','end_to_end_passed','status')
        delta={k:{'before':before.get(k),'after':d.get(k)} for k in keys if before.get(k)!=d.get(k)}
        if delta:changes.append({'id':case.id,'repeat_index':slot['repeat_index'],'directory':slot['directory'],'changes':delta})
        rows.append({**old,'previous_discovery':{k:before.get(k) for k in keys},'discovery':d,'efficiency':eff})
    return {'mode':'offline_rescore','source_report':str(path),'source_report_sha256':sha256(path.read_bytes()).hexdigest(),
            'rescore_identity':current,'rubric_revision':RUBRIC_REVISION,'source_complete':original.get('complete'),
            'manifest':manifest,'complete':original.get('complete'),'scheduled':len(slots),'completed':len(rows),'stop_reason':original.get('stop_reason'),
            'score_changes':changes,'rows':rows,**summary(rows),'stability':stability(rows,selected,repeats),
            'by_round':{str(n):summary([r for r in rows if r['repeat_index']==n]) for n in range(1,repeats+1)},
            'by_category':{c:summary([r for r in rows if r['category']==c]) for c in sorted({x.category for x in selected})}}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--source',required=True,type=Path);p.add_argument('--output',required=True,type=Path);a=p.parse_args()
    report=replay(a.source);a.output.parent.mkdir(parents=True,exist_ok=True)
    with a.output.open('x',encoding='utf-8') as f:json.dump(report,f,ensure_ascii=False,indent=2)
    print(json.dumps({'completed':report['completed'],'scheduled':report['scheduled'],'changed_scores':len(report['score_changes']),
                      'discovery':report['discovery_summary']['end_to_end']},ensure_ascii=True))


if __name__=='__main__':main()
