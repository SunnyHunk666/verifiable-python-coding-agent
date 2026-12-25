"""Run the structured-v1 end-to-end suite, using the real Web interpretation path.

Offline: python -m evals.dev_acceptance.structured_benchmark --self-check --output ...
Live small: python -m evals.dev_acceptance.structured_benchmark --run --smoke --controls ... --output ...
Live all: omit --smoke. Requires successful independently calibrated controls.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

from .structured_cases import SCENARIOS, SMOKE_IDS
from .structured_grader import setup, control, grade
from .run import ROOT, run_worker, save, load_dict, attach_observations, worker_budget
from evals.experiment_metrics import fingerprint, run_manifest, summarize_attempts, ratio, read_json
from .discovery_eval import score_discovery, summarize_discovery, DISCOVERY_EVAL_VERSION
from .structured_route_contract import ROUTE_RUBRIC_VERSION

VERSION = 'structured-v1'
REQUEST_VERSION = 2  # Full normative behavior is visible before routing.


def identity(scenarios=SCENARIOS):
    files = ('structured_cases.py', 'structured_grader.py', 'cases.py', 'transfer_cases.py', 'grader.py', 'pytest_evidence.py', 'structured_route_contract.py', 'discovery_eval.py')
    return {'suite': VERSION, 'route_rubric_version': ROUTE_RUBRIC_VERSION, 'discovery_eval_version': DISCOVERY_EVAL_VERSION, 'dataset_sha256': sha256(json.dumps([asdict(s) for s in scenarios], sort_keys=True, ensure_ascii=True).encode()).hexdigest(),
            'grader_sources': {f: sha256((Path(__file__).parent / f).read_bytes()).hexdigest() for f in files}}


def calibrate(output, scenarios=SCENARIOS, workers=4):
    frozen = identity()
    rows = []
    def job(s):
        try:
            return control(s, output / s.id)
        except Exception as exc:
            return {'id': s.id, 'passed': False, 'error_type': type(exc).__name__, 'error': str(exc)}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for row in pool.map(job, scenarios):
            rows.append(row)
            complete = len(rows) == len(scenarios)
            report = {'identity': frozen, 'selected': [s.id for s in scenarios], 'complete': complete,
                      'passed': complete and all(r['passed'] for r in rows) and identity() == frozen, 'rows': rows}
            save(output / 'self_check.json', report)
            print(json.dumps({'id': row['id'], 'control': row['passed'], 'reason': row.get('oracle', {}).get('reason'), 'error': row.get('error')}, ensure_ascii=True), flush=True)
    return report


def full_request(s):
    # The router cannot read the README before producing a Goal. A requirement
    # needed to disambiguate behavior must be in the actual user input, not
    # merely in the post-routing public context.
    return s.request + '\n?????' + s.case.specification


def public_request(s, workspace, max_steps):
    # This file is outside the agent workspace. The rubric only checks a route
    # already produced by the real router; it is NOT the plan given to ReAct.
    return {'router': 'structured', 'goal': full_request(s), 'workspace': str(workspace.resolve()),
            'public_specification': s.case.specification, 'benchmark_route_contract': s.route_contract(),
            'max_steps_per_flow': max_steps}


def attempt(s, folder, timeout, max_steps):
    folder.mkdir(parents=True, exist_ok=False)
    workspace = folder / 'workspace'
    setup(s, workspace)
    public = folder / 'public.json'
    save(public, public_request(s, workspace, max_steps))
    agent, process, wall = run_worker(public, folder / 'agent.json', timeout)
    if not agent:
        agent = {**load_dict(folder / 'progress.json'), 'settings': load_dict(folder / 'settings.json'),
                 'outcome': 'worker_error', 'tokens_complete': False}
    agent = attach_observations(agent, folder)
    route = load_dict(folder / 'route.json')
    check = load_dict(folder / 'route_check.json')
    observed = route.get('decision', {}).get('kind')
    handoff = load_dict(folder / 'handoff.json')
    route_correct = check.get('execution_gate_matches', check.get('matches')) is True if observed == 'goal' else False if observed else None
    requests = agent.get('requests') or {}
    provider_blocked = (not requests.get('succeeded') and not agent.get('tool_calls') and
                        (any(k in requests.get('errors', {}) for k in ('AuthenticationError', 'APIConnectionError', 'PermissionDeniedError', 'RateLimitError'))
                         or 'provider has no API key' in str(agent.get('reason', ''))))
    if provider_blocked:
        agent['outcome'] = 'environment_blocked'
    started = time.monotonic()
    try:
        judged = grade(s, workspace, folder / 'grader')
    except Exception as exc:
        judged = {'passed': False, 'measurement_error': type(exc).__name__}
    grade_seconds = time.monotonic() - started
    save(folder / 'grade.json', judged)
    discovery = score_discovery(s, route, agent, read_json(folder / 'trace.json'), judged)
    save(folder / 'discovery.json', discovery)
    row = {'id': s.id, 'kind': s.kind, 'mode': s.mode, 'pathless': s.pathless,
           'multi_action': s.multi_action, 'agent': agent, 'agent_wall_seconds': wall, 'worker_process': process,
           'grader_seconds': grade_seconds, 'grade': judged, 'artifact_passed': judged['passed'],
           'workflow_done': agent.get('outcome') == 'done', 'discovery': discovery, 'measurement_error': bool(judged.get('measurement_error')),
           'eligible_for_capability_metrics': not provider_blocked and not bool(judged.get('measurement_error')),
           'route': {'observed': observed, 'source': route.get('source'), 'reason': route.get('reason'), 'decision_reason': route.get('decision', {}).get('reason'),
                     'matches': discovery['route_match'], 'worker_matches': route_correct, 'handoff_contract_equal': bool(handoff.get('route_contract') and handoff.get('route_contract') == handoff.get('executor_contract'))}}
    save(folder / 'row.json', row)
    return row


def report_rows(rows):
    graded_routes = [r for r in rows if r['route']['matches'] is not None and r['agent']['outcome'] != 'environment_blocked']
    return {'p0': summarize_attempts(rows), 'discovery_summary': summarize_discovery(rows),
            'route_match': ratio(sum(r['route']['matches'] is True for r in graded_routes), len(graded_routes)),
            'unobserved_routes': len(rows) - len(graded_routes),
            'route_sources': dict(Counter(r['route']['source'] or 'unknown' for r in rows)),
            'by_kind': {kind: summarize_attempts([r for r in rows if r['kind'] == kind]) for kind in ('fix', 'feature', 'test_generation')},
            'by_mode': {mode: summarize_attempts([r for r in rows if r['mode'] == mode]) for mode in ('implementation', 'compound', 'test_generation')}}


def validate_controls(path, selected):
    report = load_dict(path)
    if report.get('identity') != identity() or not report.get('complete') or not report.get('passed'):
        raise ValueError('controls do not match the current suite/grader or failed; recalibrate')
    passed = {r['id'] for r in report.get('rows', []) if r['passed']}
    if set(s.id for s in selected) - passed:
        raise ValueError('selected task lacks passing controls')


def run(output, selected, timeout, max_steps, controls, *, stop_on_provider_error=True):
    validate_controls(controls, selected)
    frozen = identity()
    configuration = {**worker_budget(timeout), 'max_steps_per_flow': max_steps, 'max_iterations': 8,
                     'router': 'structured', 'auto_commit': False, 'model_fallback': False, 'selected': [s.id for s in selected],
                     'request_version': REQUEST_VERSION, 'route_rubric_version': ROUTE_RUBRIC_VERSION, 'discovery_eval_version': DISCOVERY_EVAL_VERSION,
                     'controls_sha256': sha256(controls.read_bytes()).hexdigest()}
    rows = []
    with patch.dict(os.environ, OPENCLAW_AUTO_COMMIT='0', OPENCLAW_NO_MODEL_FALLBACK='1', OPENCLAW_DISABLE_FALLBACK='1',
                    PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH']):
        manifest = run_manifest(ROOT, dataset=[{'scenario': asdict(s), 'request': full_request(s)} for s in selected], configuration=configuration)
        manifest['suite_identity'] = frozen
        manifest['request_sha256'] = sha256(json.dumps([full_request(s) for s in selected], ensure_ascii=True).encode()).hexdigest()
        manifest['note'] = 'Request v2 exposes existing public specification before routing. Discovery rubric v2 is observational; behavioral grading is unchanged.'
        save(output / 'run_manifest.json', manifest)
        report = {'manifest': manifest, 'complete': False, 'scheduled': len(selected), 'completed': 0, 'rows': rows, **report_rows(rows)}
        save(output / 'results.json', report)
        for scenario in selected:
            if fingerprint(ROOT)['sha256'] != manifest['source']['sha256'] or identity() != frozen:
                raise RuntimeError('source or dataset changed during run; preserve partial results')
            row = attempt(scenario, output / scenario.id, timeout, max_steps)
            rows.append(row)
            report.update(report_rows(rows), completed=len(rows), complete=len(rows) == len(selected))
            if fingerprint(ROOT)['sha256'] != manifest['source']['sha256'] or identity() != frozen:
                report.update(complete=False, stop_reason='source changed during attempt')
                save(output / 'results.json', report)
                raise RuntimeError(report['stop_reason'])
            if stop_on_provider_error and row['agent']['outcome'] == 'environment_blocked':
                report['stop_reason'] = 'provider unavailable before execution'
                save(output / 'results.json', report)
                print(json.dumps({'id': row['id'], 'outcome': row['agent']['outcome'], 'stop': True}), flush=True)
                break
            save(output / 'results.json', report)
            print(json.dumps({'id': row['id'], 'route_match': row['route']['matches'], 'outcome': row['agent']['outcome'],
                              'artifact_passed': row['artifact_passed'], 'seconds': round(row['agent_wall_seconds'], 2)}), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_mutually_exclusive_group(required=True)
    command.add_argument('--self-check', action='store_true')
    command.add_argument('--run', action='store_true')
    command.add_argument('--list', action='store_true')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--controls', type=Path, help='Path to calibrated self_check.json')
    parser.add_argument('--smoke', action='store_true')
    parser.add_argument('--task', action='append', default=[])
    parser.add_argument('--timeout', type=int, default=300)
    parser.add_argument('--max-steps', type=int, default=80)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if args.smoke and args.task:
        parser.error('use --smoke or --task, not both')
    ids = SMOKE_IDS if args.smoke else args.task
    if set(ids) - {s.id for s in SCENARIOS}:
        parser.error('unknown task')
    selected = [s for s in SCENARIOS if not ids or s.id in ids]
    if args.list:
        print(json.dumps([{'id': s.id, 'kind': s.kind, 'mode': s.mode, 'request': full_request(s), 'request_version': REQUEST_VERSION,
                           'pathless': s.pathless, 'multi_action': s.multi_action} for s in selected], ensure_ascii=False, indent=2))
        return
    if not args.output or not 30 <= args.timeout <= 3600 or not 1 <= args.max_steps <= 200 or not 1 <= args.workers <= 4:
        parser.error('provide output, timeout 30..3600, max-steps 1..200, workers 1..4')
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    if args.self_check:
        report = calibrate(output, selected, args.workers)
        raise SystemExit(0 if report['passed'] else 1)
    if not args.controls:
        parser.error('--run requires --controls self_check.json')
    report = run(output, selected, args.timeout, args.max_steps, args.controls.resolve())
    print(json.dumps({'scheduled': report['scheduled'], 'completed': report['completed'], 'joint_success': report['p0']['joint_success_rate'], 'complete': report['complete']}, ensure_ascii=True))
    raise SystemExit(0 if report['complete'] else 2)


if __name__ == '__main__':
    main()
