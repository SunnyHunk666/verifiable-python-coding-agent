"""Pytest plugin for grader-owned collection and execution evidence."""
import json
from pathlib import Path
import runpy

import pytest


Evidence = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/verification/pytest_observer.py"))["Evidence"]


def run(root, evidence_path, targets):
    root = Path(root)
    evidence = Evidence(root)
    args = ["-q", "-p", "no:cacheprovider", "--confcutdir", str(root),
            "-c", str(root / "pytest.ini"), *targets]
    code = pytest.main(args, plugins=[evidence])
    Path(evidence_path).write_text(json.dumps({
        "items": list(evidence.items.values()), "collection_errors": evidence.collection_errors,
    }, ensure_ascii=True), encoding="utf-8")
    return code
