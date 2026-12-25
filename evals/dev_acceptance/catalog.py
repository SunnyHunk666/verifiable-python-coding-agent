"""Controller-only suite selection and reproducibility fingerprints."""
from dataclasses import asdict
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys

SUITES = ("pilot", "transfer")


def get_cases(suite):
    if suite == "pilot":
        from .cases import CASES
        return CASES
    if suite == "transfer":
        from .transfer_cases import TRANSFER_CASES
        frozen = json.loads(Path(__file__).with_name("transfer_manifest.json").read_text(encoding="utf-8"))
        if suite_manifest(suite, TRANSFER_CASES) != frozen:
            raise ValueError("transfer-v1 material changed; preserve this suite and introduce a new version")
        return TRANSFER_CASES
    raise ValueError("unknown suite")


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def suite_manifest(suite, cases):
    from .grader import public_files
    return {"suite": suite, "suite_version": 1, "task_count": len(cases),
            "task_granularity": "authored synthetic Python modules",
            "public_fingerprint": _hash([{ "id": c.id, "kind": c.kind, "goal": c.goal,
                "specification": c.specification, "files": public_files(c)} for c in cases]),
            "evaluation_fingerprint": _hash([asdict(c) for c in cases]),
            "tasks": [{"id": c.id, "kind": c.kind} for c in cases]}


def implementation_fingerprint(root):
    root = Path(root)
    files = [root / "config.yaml"]
    for directory in ("agent", "core", "tools", "intent", "evals/dev_acceptance"):
        package = root / directory
        files.extend(p for p in package.rglob("*.py")
                     if not p.name.startswith("test_") and "tests" not in p.relative_to(package).parts[:-1])
    return _hash({p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in sorted(set(files))})


def execution_environment():
    versions = {}
    for package in ("pytest", "openai", "pyyaml", "ddgs"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    return {"python": sys.version.split()[0], "executable": sys.executable, "packages": versions,
            "agent_flags": {key: os.environ.get(key) for key in ("OPENCLAW_TOOL_PROFILE", "OPENCLAW_CODING_WORKFLOW")}}
