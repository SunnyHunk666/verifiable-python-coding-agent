"""Run as a script inside the pinned pytest container. Only /tmp is writable."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
from zipfile import ZipFile

import pytest

work = Path(tempfile.mkdtemp())
packages = work / "packages"
packages.mkdir()
for name, digest in json.loads(sys.argv[1]).items():
    asset = Path("/fixtures") / name
    if hashlib.sha256(asset.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Plugin fixture hash mismatch: {name}")
    if name.endswith(".whl"):
        with ZipFile(asset) as wheel:
            wheel.extractall(packages)
    else:
        with tarfile.open(asset) as archive:
            plugin = archive.extractfile("pytest-black-0.3.12/pytest_black.py").read()
            (packages / "pytest_black.py").write_bytes(plugin)

sys.path.insert(0, str(packages))
os.environ["PYTHONPATH"] += os.pathsep + str(packages)
os.environ["HOME"] = str(work)
case = work / "case"
case.mkdir()
os.chdir(case)
Path("test_something.py").touch()

items, errors, calls, setup_errors = [], [], [], []


class Observer:
    def pytest_collection_finish(self, session):
        items.extend([i.nodeid, type(i).__module__, type(i).__name__] for i in session.items)

    def pytest_collectreport(self, report):
        if report.failed:
            errors.append(str(report.longrepr))

    def pytest_runtest_logreport(self, report):
        if report.when == "setup" and not report.passed:
            setup_errors.append(str(report.longrepr))
        if report.when == "call":
            calls.append([report.nodeid, report.outcome])


code = pytest.main(["-p", "pytest_black", "--black", "-q", "test_something.py"], plugins=[Observer()])
print("OPENCLAW_PUBLIC_REPRO=" + json.dumps(dict(code=int(code), module=pytest.__file__,
      items=items, calls=calls, collection_errors=errors, setup_errors=setup_errors)))
sys.exit(code)
