"""Compare new public tests on isolated copies of the task's initial and current sources."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
from zipfile import ZipFile

from agent.contracts import contract_id
from core.request_budget import closeout_command_timeout
from tools.verification.implementation_evidence import compare_trials
from tools.verification.verification_cache import fingerprint, runtime_excludes
from .repository_runtime import public_validation_runner


def _read(root, name, digest):
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ValueError("File resolves outside the public workspace")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Workspace changed while preparing paired verification")
    return data


def capture_public_baseline(runtime, spec, repository, metadata_dir):
    """Freeze the pre-edit public inputs for isolated comparisons within this task."""
    root = Path(spec.workspace_root).resolve()
    metadata = Path(metadata_dir).resolve()
    image = repository["docker_image"]
    if metadata.is_relative_to(root) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("Use a private task directory and a pinned Docker image for paired tests")
    metadata.mkdir(parents=True, exist_ok=True)
    generation = runtime.goal.generation
    snapshot = metadata / f"paired-baseline-{generation}.zip"
    identity = json.dumps([contract_id(spec), image, repository["package_root"]]).encode()
    exclude = runtime_excludes(runtime.context, runtime.memory_manager)
    if not snapshot.exists():
        if runtime.goal.progress.artifact_baselines:
            raise ValueError("Cannot establish an initial baseline after task edits")
        files = {}
        initial = fingerprint(root, bounded=False, exclude=exclude, file_digests=files)
        if initial is None:
            raise ValueError("Cannot fingerprint the initial workspace")
        with tempfile.TemporaryDirectory(dir=metadata) as temp:
            candidate = Path(temp) / "baseline.zip"
            with ZipFile(candidate, "w") as archive:
                archive.comment = identity
                for name, digest in files.items():
                    archive.writestr(name, _read(root, name, digest))
            if initial != fingerprint(root, bounded=False, exclude=exclude):
                raise ValueError("Initial workspace changed during baseline capture")
            try:
                os.link(candidate, snapshot)  # Publish complete bytes without replacing another task's baseline.
            except FileExistsError:
                pass
    with ZipFile(snapshot) as archive:
        if archive.comment != identity:
            raise ValueError("Saved paired baseline belongs to a different task or execution profile")
        initial_files = {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()}
    baseline_digest = hashlib.sha256(json.dumps(initial_files, sort_keys=True).encode()).hexdigest()
    return snapshot, initial_files, baseline_digest


def paired_test_runner(runtime, spec, repository, metadata_dir):
    root = Path(spec.workspace_root).resolve()
    metadata = Path(metadata_dir).resolve()
    image = repository["docker_image"]
    generation = runtime.goal.generation
    snapshot, initial_files, baseline_digest = capture_public_baseline(runtime, spec, repository, metadata)

    def run_pair(expected, deadline):
        if runtime.goal.generation != generation or runtime.goal.spec != spec:
            raise ValueError("Paired runner belongs to another task")
        current = {}
        exclusions = runtime_excludes(runtime.context, runtime.memory_manager)
        if fingerprint(root, bounded=False, exclude=exclusions, file_digests=current) != expected:
            return {"verdict": "inputs_changed"}
        changed = {p: current.get(p) for p in sorted(initial_files.keys() | current.keys())
                   if initial_files.get(p) != current.get(p)}
        tests = []
        for name, digest in changed.items():
            path = Path(name)
            if digest is None or not spec.file_policy.allows_write(path):
                return {"verdict": "outside_contract", "path": name}
            if any(path.is_relative_to(t) for t in spec.file_policy.test_roots):
                if name in initial_files:
                    return {"verdict": "outside_contract", "path": name}
                tests.append(name)
        if not tests or len(tests) == len(changed):
            return {"verdict": "missing_artifacts"}
        changes = {name: _read(root, name, digest) for name, digest in changed.items()}
        trials = []
        with tempfile.TemporaryDirectory(dir=metadata) as temp, ZipFile(snapshot) as archive:
            for side in ("base", "submitted"):
                workspace = Path(temp) / side
                for name in initial_files.keys() | changed.keys():
                    if side == "base" and name not in initial_files and name not in tests:
                        continue
                    path = workspace / name
                    path.resolve().relative_to(workspace)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if name in changes and (side == "submitted" or name in tests):
                        path.write_bytes(changes[name])
                    elif name in initial_files:
                        data = archive.read(name)
                        if hashlib.sha256(data).hexdigest() != initial_files[name]:
                            raise ValueError("Saved public baseline changed")
                        path.write_bytes(data)
                runner = public_validation_runner(workspace, {**repository, "public_nodes": []}, Path(temp),
                                                  failure_locations=True)
                args = shlex.join(["python", "-m", "pytest", "-q", *tests])
                try:
                    result = runner(args, workspace, closeout_command_timeout(55, deadline))
                except subprocess.TimeoutExpired:
                    return {"verdict": "unusable_execution", "reason": f"{side} timed out"}
                code, output = result
                observed = getattr(result, "observation", {})
                trials.append({**observed, "items": observed.get("items", []), "exit_code": code,
                               "infrastructure_errors": not observed, "output": output})
        if fingerprint(root, bounded=False, exclude=exclusions) != expected:
            return {"verdict": "inputs_changed"}
        return {**compare_trials(*trials, tests), "artifacts": changed, "tests": tests,
                "baseline_sha256": baseline_digest, "image": image}

    return run_pair
