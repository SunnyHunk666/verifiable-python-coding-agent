"""Exercise default retention and the three policies from the linked public proposal."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

work = Path(tempfile.mkdtemp())
os.chdir(work)
Path("test_example.py").write_text('''from pathlib import Path

def remember(label, tmp_path):
    (tmp_path / "payload").write_text(label)
    Path(label).write_text(str(tmp_path))

def test_pass(tmp_path):
    remember("passed", tmp_path)

def test_fail(tmp_path):
    remember("failed", tmp_path)
    assert False, "public retention failure"
''')

sessions = []
roots = []
for policy in ["default"] * 4 + ["failed", "all", "none"]:
    parent = work / "sessions" / policy
    parent.mkdir(parents=True, exist_ok=True)
    for label in ("passed", "failed"):
        Path(label).unlink(missing_ok=True)
    opts = [] if policy == "default" else ["-o", "tmp_path_retention_policy=" + policy]
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=short", *opts, "test_example.py"],
                            env={**os.environ, "PYTEST_DEBUG_TEMPROOT": str(parent)},
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    row = dict(policy=policy, code=result.returncode, summary=result.stdout.strip().splitlines()[-1:],
               intended_failure="AssertionError: public retention failure" in result.stdout,
               paths={}, retained={})
    for label in ("passed", "failed"):
        record = Path(label)
        if record.is_file():
            path = Path(record.read_text())
            row["paths"][label] = str(path.relative_to(work))
            if (path / "payload").is_file():
                row["retained"][label] = True if (path / "payload").read_text() == label else "changed"
            else:
                row["retained"][label] = "empty" if path.exists() else False
    if policy == "default" and "failed" in row["paths"]:
        roots.append((work / row["paths"]["failed"]).parent)
    row["retained_sessions"] = [i for i, root in enumerate(roots, 1) if root.is_dir()]
    sessions.append(row)
print("OPENCLAW_PUBLIC_REPRO=" + json.dumps(dict(code=0, module=pytest.__file__, sessions=sessions)))
