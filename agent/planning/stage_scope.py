"""Bound deferred implementation write grants to the active plan stage.

AST definitions and static imports are evidence of ownership/relevance, not a
proof of business correctness. Inspect only files read in the current stage;
never expand scope by scanning a repository or accepting model prose alone.
"""
from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath
import re

from .discovery_binding import (
    MAX_OBSERVED_CANDIDATES, MAX_SUBJECT_BYTES, _source, definition_names, implementation_name,
    matches_definition,
)


SCOPE_BINDING_VERSION = 1
MAX_SCOPE_SOURCE_BYTES = 8 * MAX_SUBJECT_BYTES


def _symbols(task):
    values = {task.target_symbol, *(r.target_symbol for r in task.requirements)}
    return {name for name in values if name and all(p.isidentifier() for p in name.split('.'))}


@dataclass(frozen=True)
class StageScopePolicy:
    step_id: int
    current_symbols: tuple[str, ...]
    other_steps: tuple[tuple[int, tuple[str, ...]], ...]
    workflow: str

    def as_dict(self):
        return {'step_id': self.step_id, 'current_symbols': list(self.current_symbols),
                'other_step_symbols': {str(i): list(names) for i, names in self.other_steps}}


def stage_scope_policy(plan, step):
    """Apply only to deferred existing-module edits with distinguishable siblings."""
    if not 0 <= step < len(plan.tasks):
        return None
    task = plan.tasks[step]
    if task.workflow not in ('bugfix', 'feature') or task.operation != 'modify' or task.target_file:
        return None
    current = _symbols(task)
    if not current:
        return None
    other = []
    for i, sibling in enumerate(plan.tasks):
        if i != step and sibling.workflow in ('bugfix', 'feature') and sibling.mutating:
            distinct = _symbols(sibling) - current
            if distinct:
                other.append((i, tuple(sorted(distinct))))
    return StageScopePolicy(step, tuple(sorted(current)), tuple(other), task.workflow) if other else None


def stage_scope_hint(progress, step):
    policy = stage_scope_policy(progress.plan, step)
    if policy is None:
        return ''
    siblings = ', '.join(f'step {i}: {", ".join(names)}' for i, names in policy.other_steps)
    return (f'Implementation scope for step {step}: {", ".join(policy.current_symbols)}. '
            f'Other implementation targets ({siblings}) belong to different steps. '
            'Read the current definitions; grant only necessary files and statically connected supporting implementations. '
            'A defining file may remain read-only when a uniquely linked helper is the actual repair target. '
            'Do not pre-register a file that defines only another step\'s target. '
            'If no existing definition is available (e.g. adding a new symbol), choose a coherent narrow scope.')


def _module_names(path):
    parts = list(PurePosixPath(path).with_suffix('').parts)
    if parts[-1] == '__init__':
        parts = parts[:-1]
    names = {'.'.join(parts)} if parts else set()
    # Support conventional src layouts; collisions are not guessed.
    if len(parts) > 1 and parts[0] == 'src':
        names.add('.'.join(parts[1:]))
    return names


def _import_edges(trees, paths):
    """Exact workspace module aliases and relative imports, bounded by observed files."""
    aliases = {}
    for path in paths:
        for name in _module_names(path):
            aliases.setdefault(name, set()).add(path)
    edges = set()
    for path, tree in trees.items():
        targets = set()
        packages = {name if PurePosixPath(path).name == '__init__.py' else name.rpartition('.')[0]
                    for name in _module_names(path)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                targets.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                modules = set()
                if node.level:
                    for package in packages:
                        base = package.split('.') if package else []
                        if node.level <= len(base):
                            parts = base[:len(base)-node.level+1]
                            if node.module:
                                parts += node.module.split('.')
                            modules.add('.'.join(parts))
                elif node.module:
                    modules.add(node.module)
                for module in modules:
                    targets.add(module)
                    targets.update(module+'.'+alias.name for alias in node.names if alias.name != '*')
        for target in targets:
            candidates = aliases.get(target, set())
            if len(candidates) == 1:
                other = next(iter(candidates))
                if other != path:
                    edges.add((path, other))  # importer -> imported module
    return [list(pair) for pair in sorted(edges)]


def _chain(start_paths, goal, edges, blocked):
    # Follow one direction at a time. A common caller importing both modules
    # (primary <- app -> unrelated) does NOT establish a dependency between them.
    for reverse in (False, True):
        graph = {}
        for left, right in edges:
            if left not in blocked and right not in blocked:
                source, target = (right, left) if reverse else (left, right)
                graph.setdefault(source, set()).add(target)
        queue = deque([[p] for p in sorted(start_paths) if p not in blocked])
        seen = {p for p in start_paths if p not in blocked}
        while queue:
            chain = queue.popleft()
            if chain[-1] == goal:
                return chain
            for neighbor in sorted(graph.get(chain[-1], ())):
                if neighbor not in seen:
                    seen.add(neighbor)
                    queue.append(chain + [neighbor])
    return None


def _decide(policy, paths, evidence):
    """Pure decision used at registration, recovery and dispatch."""
    current = set(policy.current_symbols)
    matches = {path: set(names) for path, names in evidence['matches'].items()}
    anchors = {p: sorted(current & names) for p, names in matches.items() if current & names}
    reserved = {p: [i for i, symbols in policy.other_steps if set(symbols) & names]
                for p, names in matches.items() if not current & names and
                any(set(symbols) & names for _, symbols in policy.other_steps)}
    primary = {p: anchors[p] for p in paths if p in anchors}
    # With an existing anchored definition, another step's exclusive file is
    # not an auxiliary just because the model says it is. For bugfix, a
    # positively identified other target also cannot substitute for the current
    # repair when the current definition has not been read yet.
    conflicts = {p: reserved[p] for p in paths if p in reserved} if anchors or policy.workflow == 'bugfix' else {}
    if conflicts:
        detail = '; '.join(f'{p} belongs to step(s) {ids}' for p, ids in conflicts.items())
        raise ValueError(f'Stage scope conflict: {detail}. Read/register paths for step {policy.step_id} ({", ".join(policy.current_symbols)}), not other steps.')
    support = {}
    read_only_anchors = {}
    if anchors:
        observed_symbols = {s for names in anchors.values() for s in names}
        selected_symbols = {s for names in primary.values() for s in names}
        for symbol in sorted(selected_symbols):
            definitions = [p for p, names in primary.items() if symbol in names]
            if len(definitions)>1 and not any(all(_chain([start], p, evidence['import_edges'], set(reserved)) for p in definitions) for start in definitions):
                raise ValueError(f'Ambiguous disconnected definitions of {symbol}: {definitions}. Select the current implementation or explicitly plan separate destinations.')
        for symbol in sorted(observed_symbols-selected_symbols):
            # A bug in a called helper need not edit the public definition.
            # Accept a read-only anchor only when the observed dependency
            # chain uniquely identifies it; never grant its path implicitly.
            linked = [p for p, names in anchors.items() if symbol in names and
                      any(_chain([p], destination, evidence['import_edges'], set(reserved)) for destination in paths)]
            if len(linked)!=1:
                raise ValueError(f'Missing or ambiguous current target {symbol}: register its defining file or read a uniquely connected supporting implementation.')
            read_only_anchors.setdefault(linked[0], []).append(symbol)
        roots = {*primary, *read_only_anchors}
        for path in paths:
            if path not in primary:
                chain = _chain(roots, path, evidence['import_edges'], set(reserved))
                if not chain:
                    raise ValueError(f'{path} is not a current target or a statically connected supporting file. Register only necessary paths for step {policy.step_id}.')
                support[path] = chain
        mode = 'anchored'
    else:
        # A new symbol, parse error or semantic target may not have an AST
        # definition yet. Do not pretend a name was resolved. Keep the old
        # one-file discovery available; multiple destinations must at least be
        # connected by observed static imports (otherwise replan the task).
        if len(paths)>1:
            for start in sorted(paths):
                chains = {path: _chain([start], path, evidence['import_edges'], set()) for path in paths if path != start}
                if all(chains.values()):
                    support = chains
                    break
            else:
                raise ValueError('No current definition was observed and the proposed files have no coherent dependency chain. Narrow the scope or resolve separate tasks.')
        mode = 'unresolved'
    return {'mode': mode, 'primary_paths': primary, 'read_only_anchors': read_only_anchors,
            'support_chains': support, 'other_owned_paths': reserved}


def bind_stage_scope(progress, step, root, paths):
    policy = stage_scope_policy(progress.plan, step)
    if policy is None:
        return None
    if len(paths) != len(set(paths)) or len(paths) > MAX_OBSERVED_CANDIDATES:
        raise ValueError('Register distinct paths within the discovery evidence budget')
    # Prioritize actual proposals, then deterministically include other reads.
    observed = sorted(progress.discovery_reads - set(paths))
    candidates = list(paths) + observed[:max(0, MAX_OBSERVED_CANDIDATES-len(paths))]
    digests, trees, matches = {}, {}, {}
    total_bytes = 0
    truncated = len(observed)+len(paths)>MAX_OBSERVED_CANDIDATES
    symbols = set(policy.current_symbols).union(*(set(names) for _, names in policy.other_steps))
    for path in candidates:
        if implementation_name(path) != path:
            continue
        try:
            data = _source(root, path)
            digest = sha256(data).hexdigest()
            if progress.discovery_read_digests.get(path) != digest:
                raise ValueError(f'Read {path} again; its observed source digest is absent or stale')
        except (ValueError, OSError, RuntimeError) as exc:
            if path in paths:
                raise ValueError(str(exc)) from exc
            continue
        if total_bytes + len(data) > MAX_SCOPE_SOURCE_BYTES:
            if path in paths:
                raise ValueError('Proposed implementation files exceed the staged scope AST byte budget')
            truncated = True
            continue
        total_bytes += len(data)
        digests[path] = digest
        try:
            tree = ast.parse(data)
            names = definition_names(tree)
            trees[path] = tree
            matches[path] = sorted(s for s in symbols if matches_definition(names, path, s))
        except (SyntaxError, ValueError, UnicodeError, RecursionError, MemoryError):
            # A syntax error is itself a legitimate repair target, but cannot
            # serve as a positive symbol ownership assertion.
            continue
    if not set(paths) <= set(digests):
        raise ValueError('Every staged write path requires current read evidence')
    evidence = {'read_digests': digests, 'matches': matches,
                'import_edges': _import_edges(trees, sorted(digests)),
                'observation_truncated': truncated}
    return {'version': SCOPE_BINDING_VERSION, **policy.as_dict(), 'evidence': evidence,
            **_decide(policy, paths, evidence)}


def validate_stage_scope_receipt(progress, discovery_step, receipt):
    """Re-evaluate the durable proof; do not restore raw write_paths alone."""
    if not isinstance(receipt, dict):
        raise ValueError('invalid discovery receipt')
    policy = stage_scope_policy(progress.plan, discovery_step+1)
    proof = receipt.get('stage_scope')
    if policy is None:
        if proof is not None:
            raise ValueError('unexpected staged implementation scope proof')
        return
    if not isinstance(proof, dict) or proof.get('version') != SCOPE_BINDING_VERSION or any(proof.get(k)!=v for k,v in policy.as_dict().items()):
        raise ValueError('missing or invalid staged implementation scope proof')
    paths = receipt.get('write_paths')
    if not isinstance(paths, list) or not paths or any(not isinstance(p,str) or implementation_name(p)!=p for p in paths) or len(paths)!=len(set(paths)):
        raise ValueError('invalid staged implementation paths')
    evidence = proof.get('evidence')
    if not isinstance(evidence, dict) or set(evidence) != {'read_digests','matches','import_edges','observation_truncated'} or type(evidence['observation_truncated']) is not bool:
        raise ValueError('invalid staged scope evidence')
    digests, matches, edges = evidence['read_digests'], evidence['matches'], evidence['import_edges']
    if (not isinstance(digests,dict) or len(digests)>MAX_OBSERVED_CANDIDATES or not set(paths)<=set(digests)
            or not set(digests)<=set(receipt.get('inspected',[])) or any(implementation_name(p)!=p or not isinstance(d,str) or not re.fullmatch('[0-9a-f]{64}',d) for p,d in digests.items())):
        raise ValueError('staged scope paths lack successful read digests')
    symbols=set(policy.current_symbols).union(*(set(names) for _,names in policy.other_steps))
    if (not isinstance(matches,dict) or not set(matches)<=set(digests) or any(not isinstance(names,list) or any(not isinstance(n,str) for n in names) or names!=sorted(set(names)) or not set(names)<=symbols for names in matches.values())):
        raise ValueError('invalid symbol ownership evidence')
    if (not isinstance(edges,list) or any(not isinstance(e,list) or len(e)!=2 or any(not isinstance(p,str) or p not in digests for p in e) or e[0]==e[1] for e in edges) or edges!=[list(e) for e in sorted({tuple(e) for e in edges})]):
        raise ValueError('invalid static dependency evidence')
    decision = _decide(policy, paths, evidence)
    expected = {'version': SCOPE_BINDING_VERSION, **policy.as_dict(), 'evidence': evidence, **decision}
    if proof != expected:
        raise ValueError('staged scope proof no longer matches the plan and registered paths')
