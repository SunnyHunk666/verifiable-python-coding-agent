"""Paired real-repository experiment. Explicit shard execution; no implicit API calls."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

from .overall_real_expansion import plan, ROOT
from .overall_dataset import repository_preflight
from .discovery_transfer import runtime_identity
from .run import save
from evals.experiment_metrics import fingerprint, run_manifest

FROZEN = ROOT / 'evals/reports/whole_agent_repository_first02/manifest.json'


def frozen_plan():
    current = plan()
    archived = json.loads(FROZEN.read_text(encoding='utf8'))
    if current['dataset_sha256'] != archived['dataset_sha256']:
        raise ValueError('Dataset differs from the frozen repository-first plan')
    if runtime_identity(fingerprint(ROOT)) != archived['runtime_sha256']:
        raise ValueError('Runtime differs from the frozen repository-first plan')
    return current


def shard_slots(manifest, round_no, shard):
    slots = [s for s in manifest['schedule'] if s['round'] == round_no and s['shard'] == shard]
    if not slots or len(slots) % 2:
        raise ValueError('Specify a valid round and shard')
    if any(a['pair_id'] != b['pair_id'] or {a['arm'], b['arm']} != {'react', 'full'}
           for a, b in zip(slots[::2], slots[1::2])):
        raise ValueError('Invalid preassigned pair order')
    return slots


def summarize_group(rows):
    counts = {}
    for arm in ('react', 'full'):
        group = [r for r in rows if r['arm'] == arm and r.get('status') == 'measured']
        graded = [r for r in group if not r['grade'].get('measurement_error')]
        audited = [r for r in group if 'changed_files' in r.get('file_audit', {})]
        observed = [r for r in audited if r['file_audit']['write_audit_available']]
        times = [r['agent_wall_seconds'] for r in group if isinstance(r.get('agent_wall_seconds'), (int,float))]
        token_rows = [r['agent']['tokens'] for r in group if r['agent'].get('tokens_complete') is True
                      and isinstance(r['agent'].get('tokens'), (list,tuple)) and len(r['agent']['tokens']) == 2]
        counts[arm] = {'measured': len(group), 'graded': len(graded), 'file_audited': len(audited), 'write_attempt_audited': len(observed),
                       'artifact_passed': sum(r['artifact_passed'] for r in graded),
                       'grader_timeout_tasks': sum(any(trial.get('timed_out') for trial in r['grade'].get('trials', {}).values()) for r in graded),
                       'agent_wall_p50_seconds': median(times) if times else None,
                       'token_complete_tasks': len(token_rows),
                       'mean_tokens_complete_tasks': sum(sum(t) for t in token_rows)/len(token_rows) if token_rows else None,
                       'workflow_done': sum(r['workflow_done'] for r in group),
                       'false_done': sum(r['workflow_done'] and not r['artifact_passed'] for r in graded),
                       'passed_without_done': sum(r['artifact_passed'] and not r['workflow_done'] for r in graded),
                       'final_scope_violation_tasks': sum(bool(r['file_audit']['final_scope_violations']) for r in audited),
                       'protected_file_change_tasks': sum(bool(r['file_audit']['protected_files_changed']) for r in audited),
                       'test_only_implementation_change_tasks': sum(r['workflow'] == 'test_generation' and bool(r['file_audit']['implementation_files_changed']) for r in audited),
                       'no_change_tasks': sum(r['file_audit']['no_changes'] for r in audited),
                       'reference_diagnostic_tasks': sum(r['file_audit'].get('reference_diagnostics', {}).get('applicable', False) for r in audited),
                       'changed_non_reference_file_tasks': sum(bool(r['file_audit'].get('reference_diagnostics', {}).get('changed_non_reference_files')) for r in audited),
                       'reference_disjoint_failed_tasks': sum(not r['grade'].get('measurement_error') and not r['artifact_passed']
                            and r['file_audit'].get('reference_diagnostics', {}).get('applicable', False)
                            and bool(r['file_audit']['implementation_files_changed'])
                            and not r['file_audit']['reference_diagnostics']['overlap'] for r in audited),
                       'out_of_policy_attempt_tasks': sum(bool(r['file_audit']['out_of_policy_attempts']) for r in observed),
                       'out_of_policy_attempts': sum(len(r['file_audit']['out_of_policy_attempts']) for r in observed),
                       'blocked_write_attempts': sum(len(r['file_audit']['blocked_write_attempts']) for r in observed),
                       'unconfirmed_write_tasks': sum(bool(r['file_audit']['unconfirmed_write_attempts'] or r['file_audit']['unknown_side_effects']) for r in observed),
                       'outcomes': dict(Counter(r['agent']['outcome'] for r in group))}
    pairs = {}
    for r in rows:
        if r.get('status') == 'measured' and not r['grade'].get('measurement_error'):
            pairs.setdefault(r['pair_id'], {})[r['arm']] = r['artifact_passed']
    paired = Counter('both_pass' if p['react'] and p['full'] else 'react_only' if p['react'] else 'full_only' if p['full'] else 'both_fail'
                     for p in pairs.values() if set(p) == {'react', 'full'})
    return {'slots_recorded': len(rows), 'status_counts': dict(Counter(r['status'] for r in rows)), 'arms': counts,
            'paired_grade_count': sum(paired.values()), 'paired_grade_outcomes': dict(paired)}


def summarize(rows):
    result = summarize_group(rows)
    result['by_round'] = {str(n): summarize_group([r for r in rows if r.get('round') == n])
                          for n in sorted({r['round'] for r in rows if 'round' in r})}
    result['by_workflow'] = {kind: summarize_group([r for r in rows if r.get('workflow') == kind])
                             for kind in ('fix', 'feature', 'test_generation')}
    return result


def read_rows(output, manifest):
    rows = []
    for slot in manifest['schedule']:
        path = output / slot['directory'] / 'measurement.json'
        if path.is_file():
            row = json.loads(path.read_text(encoding='utf8'))
            if any(row.get(k) != v for k, v in slot.items()):
                raise ValueError(f'Measurement identity mismatch: {path}')
            rows.append(row)
    return rows


def execute_shard(output, manifest, slots, *, timeout=600, max_steps=100, calibration_timeout=120):
    from evals.local_bench.repo_pilot import calibrated, measure
    from evals.local_bench.data import load_candidates
    from .repository_container import boundary_probe, local_image_id
    from core.llm_config import get_config
    from dotenv import load_dotenv
    catalog = {r['id']: r for r in manifest['repository_catalog']}
    selected = [catalog[s['task_id']] for s in slots[::2]]
    # Check every selected identity before opening the model connection.
    preflight = repository_preflight(selected)
    if preflight['archive_verified'] != len(selected) or preflight['current_images_match'] != len(selected):
        raise RuntimeError(f'Preflight blocked: archive {preflight["archive_verified"]}/{len(selected)}, Docker images {preflight["current_images_match"]}/{len(selected)}. Start Docker and restore the qualified image IDs.')
    load_dotenv(ROOT / '.env', override=False)
    os.environ['OPENCLAW_NO_MODEL_FALLBACK'] = '1'
    os.environ['OPENCLAW_AUTO_COMMIT'] = '0'
    provider, model = get_config(reload=True).resolve_tier('primary')
    if not provider.api_key:
        raise RuntimeError('No configured primary API key')
    settings = {'timeout_seconds': timeout, 'max_steps_per_flow': max_steps, 'max_iterations': 8,
                'calibration_timeout': calibration_timeout, 'model': model, 'completion_control': 'explicit_model_report',
                'isolation': 'same read-only Docker and public file policy', 'model_fallback': False}
    identity = run_manifest(ROOT, dataset=manifest['dataset_sha256'], configuration=settings)
    # Only stable fields are compared; no timestamps or environment-specific Git status.
    lock = {'dataset_sha256': manifest['dataset_sha256'], 'source_sha256': identity['source']['sha256'], 'configuration': settings,
            'provider_kind': identity['provider_kind'], 'endpoint_host': urlsplit(provider.base_url).hostname,
            'flags': identity['flags'], 'environment': identity['environment'], 'experiment_manifest': manifest['suite']}
    output.mkdir(parents=True, exist_ok=True)
    lock_path = output / 'experiment_lock.json'
    if lock_path.exists():
        if json.loads(lock_path.read_text(encoding='utf8')) != lock:
            raise ValueError('Experiment configuration/source changed; use a new output directory')
    else:
        if any(output.iterdir()):
            raise ValueError('Output directory is not empty and has no experiment lock')
        save(lock_path, lock)
        save(output / 'run_manifest.json', identity)
    cases = {c.instance_id: c for c in load_candidates(max_patch_files=4, max_f2p=10, max_p2p=130)}
    for a, b in zip(slots[::2], slots[1::2]):
        pair_dir = output / a['pair_id']
        row = catalog[a['task_id']]
        qual = row['qualification']
        case = cases[row['id']]
        image = qual['image_id']
        if local_image_id(qual['image']) != image:
            raise RuntimeError('Docker image identity changed')
        # No overwrite of partial or completed runs. Calibrate once per pair, both arms use same private oracle.
        if all((output / s['directory'] / 'measurement.json').is_file() for s in (a,b)):
            continue
        if pair_dir.exists():
            raise RuntimeError(f'Partial pair already exists: {pair_dir}; preserve it and use a new output directory rather than silently retrying')
        pair_dir.mkdir(parents=True)
        boundary_probe(pair_dir / 'boundary', image)
        control = calibrated(case, pair_dir / 'calibration', docker_image=image, timeout=calibration_timeout)
        eligible = (control['eligible'] and control['base_commit'] == qual['base_commit']
                    and control['reference_sha256'] == qual['reference_sha256']
                    and control['upstream_tests_sha256'] == qual['upstream_tests_sha256'])
        for slot in (a,b):
            folder = output / slot['directory']
            folder.mkdir()
            if eligible:
                if fingerprint(ROOT)['sha256'] != lock['source_sha256']:
                    raise RuntimeError('Evaluation source changed during experiment')
                measured = measure(case, folder, timeout, task=qual['task'], variant='candidate',
                                   grader_dir=pair_dir / 'calibration' / 'grader', docker_image=image,
                                   max_steps=max_steps, acceptance_timeout=calibration_timeout, whole_agent_arm=slot['arm'])
                rec = {**slot, **measured, 'status': 'measured'}
            else:
                rec = {**slot, 'status': 'calibration_ineligible', 'reason': control['status']}
            save(folder / 'measurement.json', rec)
            print(f'{slot["pair_id"]} {slot["arm"]}: {rec["status"]} artifact={rec.get("artifact_passed")} done={rec.get("workflow_done")}', flush=True)
        save(output / 'summary.json', summarize(read_rows(output, manifest)))
    return summarize(read_rows(output, manifest))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--list', action='store_true')
    mode.add_argument('--preflight', action='store_true')
    mode.add_argument('--run', action='store_true')
    mode.add_argument('--summary', action='store_true')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--round', type=int, default=1)
    parser.add_argument('--shard', type=int, default=1)
    parser.add_argument('--timeout', type=int, default=600)
    parser.add_argument('--max-steps', type=int, default=100)
    parser.add_argument('--calibration-timeout', type=int, default=120)
    args = parser.parse_args()
    manifest = frozen_plan()
    if not (args.list or args.preflight) and args.output is None:
        parser.error('--output required')
    if args.summary:
        result = summarize(read_rows(args.output.resolve(), manifest))
    else:
        slots = shard_slots(manifest, args.round, args.shard)
        if args.list:
            result = slots
        elif args.preflight:
            catalog = {r['id']: r for r in manifest['repository_catalog']}
            result = repository_preflight([catalog[s['task_id']] for s in slots[::2]])
        else:
            if args.timeout < 60 or args.max_steps < 2 or args.calibration_timeout < 5:
                parser.error('Invalid experiment budgets')
            result = execute_shard(args.output.resolve(), manifest, slots, timeout=args.timeout,
                                   max_steps=args.max_steps, calibration_timeout=args.calibration_timeout)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
