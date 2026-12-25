"""Replay exact archived discovery model replies against fresh public workspaces.

This measures route compatibility only, not new model or ReAct success.
Missing replies are reported, never replaced with a regenerated answer.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from agent.goal_resolver import Goal
from evals.experiment_metrics import fingerprint
from web.server import WebSession, _decision_payload, resolve_structured_turn
from .discovery_benchmark import public_request
from .discovery_cases import DISCOVERY_CASES
from .discovery_specialized_eval import route_check
from .discovery_transfer import runtime_identity
from .discovery_transfer_cases import HOLDOUT_CASES
from .testgen_stability_cases import SCENARIOS


def load(path):
    return json.loads(path.read_text(encoding='utf8'))


def replay(archives, previous=None):
    cases = {c.id: c for c in (*DISCOVERY_CASES, *HOLDOUT_CASES, *(s.case for s in SCENARIOS))}
    baseline = {(r['suite'], r['id'], r['repeat']): r['new_route_match']
                for r in (load(previous)['rows'] if previous else [])}
    rows, counts = [], {}
    for archive in archives:
        suite = archive.name
        transitions = Counter()
        missing = 0
        for path in sorted(archive.glob('round_*/*/route.json')):
            record = load(path)
            case = cases[path.parent.name]
            repeat = int(path.parent.parent.name.split('_')[-1])
            raw = record.get('raw_model_output')
            if not raw:
                missing += 1
                continue
            text = load(path.parent / 'public.json')['goal']
            old = route_check(case, (record.get('decision') or {}).get('spec') or {})['matches']
            before = baseline.get((suite, case.id, repeat), old)
            with TemporaryDirectory(prefix='route_replay_') as temp:
                workspace = Path(temp)
                if public_request(case, workspace, 100)['goal'] != text:
                    raise ValueError(f'Archived request differs from case: {case.id}')
                for name, content in case.public_files().items():
                    file = workspace / name
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_bytes(content.encode('utf8'))
                client = Mock()
                client.chat.return_value = {'content': raw}
                reading, goal = resolve_structured_turn(text, workspace, WebSession(), client_factory=lambda: client)
                checked = (route_check(case, _decision_payload(goal)['spec']) if isinstance(goal, Goal)
                           else {'matches': False, 'errors': [reading.reason or type(goal).__name__]})
            after = checked['matches']
            rows.append({'suite': suite, 'id': case.id, 'repeat': repeat, 'original_route_match': old,
                         'previous_replay_match': before, 'new_route_match': after,
                         'errors': checked['errors'], 'source': reading.source})
            transitions[f'{before}->{after}'] += 1
        counts[suite] = {'replayed': sum(transitions.values()), 'missing_raw': missing,
                         'transitions': dict(transitions)}
    return {'mode': 'offline_route_replay', 'runtime_sha256': runtime_identity(fingerprint(Path.cwd())),
            'counts': counts, 'rows': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', action='append', required=True, type=Path)
    parser.add_argument('--previous', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    result = replay(args.archive, args.previous)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf8') as file:
        json.dump(result, file, ensure_ascii=False, indent=2)
    print(json.dumps(result['counts'], indent=2))


if __name__ == '__main__':
    main()
