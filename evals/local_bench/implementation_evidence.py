"""Offline comparison of identical added tests on a base and a submitted implementation."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from evals.local_bench.repo_pilot import generated_test_trial, manifest
from tools.verification.implementation_evidence import compare_trials


def _digest(entries):
    return hashlib.sha256(json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _inputs(base, submitted, files, image):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image or ""):
        raise ValueError("Expected an immutable local Docker image ID")
    if not files or len(files) != len(set(files)) or any(
        PurePosixPath(p).as_posix() != p or Path(p).is_absolute() or ".." in Path(p).parts
        or not Path(p).name.startswith("test_") or Path(p).suffix != ".py" for p in files
    ):
        raise ValueError("Expected distinct repository-relative pytest files")
    if base.package_root != submitted.package_root or base.repo_dir.resolve() == submitted.repo_dir.resolve():
        raise ValueError("Expected separate workspaces with the same package import root")
    first, second = manifest(base.repo_dir), manifest(submitted.repo_dir)
    if any(p not in first or first[p] != second.get(p) for p in files):
        raise ValueError("Both workspaces must contain the same submitted test bytes")
    return {"base_tree_sha256": _digest(first), "submitted_tree_sha256": _digest(second),
            "tests": {p: first[p] for p in files}, "test_order": list(files),
            "docker_image": image, "package_root": base.package_root}


def receipt_current(receipt, base, submitted, files, image):
    if receipt.get("verdict") == "inputs_changed":
        return False
    try:
        return receipt["inputs"] == _inputs(base, submitted, files, image)
    except (ValueError, OSError):
        return False


def measure(base, submitted, files, image, folder):
    inputs = _inputs(base, submitted, files, image)
    folder.mkdir(parents=True)
    pair = [generated_test_trial(ws, "python", files, folder / (label + ".json"), docker_image=image)
            for label, ws in (("base", base), ("submitted", submitted))]
    receipt = {"inputs": inputs, **compare_trials(*pair, files)}
    if not receipt_current(receipt, base, submitted, files, image):
        receipt["verdict"] = "inputs_changed"
    return receipt
