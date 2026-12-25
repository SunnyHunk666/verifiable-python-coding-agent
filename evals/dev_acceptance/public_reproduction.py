"""Run registered public issue examples in a pinned, offline repository container."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from zipfile import ZipFile

from core.request_budget import closeout_command_timeout
from tools.verification.verification_cache import fingerprint, runtime_excludes
from .paired_tests import _read, capture_public_baseline
from .delivery_examples import BLACK, BLACK_CACHE, BLACK_LOCK, PUBLIC_CASES, RETENTION, SOURCES, classify_black, classify_retention
from .public_examples import EXAMPLES, FLASK_DRIVER, PYTEST_DRIVER, STEPWISE, SUBDOMAIN, classify
from .repository_container import command


DECORATOR_PROFILE = "pytest-undefined-decorator-v1"
PROFILES = {DECORATOR_PROFILE: "@deco\ndef test():\n    pass\n", **EXAMPLES, **PUBLIC_CASES}
MARKER = "OPENCLAW_PUBLIC_REPRO="
DRIVER = """
import json, os, sys, tempfile
from pathlib import Path
import pytest

os.chdir(tempfile.mkdtemp())
name = "test_example.py"
Path(name).write_text(sys.argv[1], encoding="utf-8")
internal, collection = [], []
class Observe:
    def pytest_internalerror(self, excrepr, excinfo):
        internal.append([excinfo.typename, str(excinfo.value)])
    def pytest_collectreport(self, report):
        if report.failed:
            crash = getattr(report.longrepr, "reprcrash", None)
            collection.append(dict(node=report.nodeid, file=Path(str(getattr(crash, "path", ""))).name,
                                   line=getattr(crash, "lineno", None), message=getattr(crash, "message", "")))

code = pytest.main(["-q", "--tb=short", name], plugins=[Observe()])
print("OPENCLAW_PUBLIC_REPRO=" + json.dumps(dict(
    code=int(code), internal=internal, collection=collection, module=pytest.__file__)))
sys.exit(code)
"""


def observe(root, repository, profile, deadline):
    timeout = closeout_command_timeout(35, deadline)
    driver = {DECORATOR_PROFILE: DRIVER, SUBDOMAIN: FLASK_DRIVER}.get(profile, PYTEST_DRIVER)
    options = {}
    if profile == BLACK:
        if not BLACK_CACHE.is_dir():
            return {"status": "unusable_execution", "detail": "Pinned pytest-black fixture cache missing"}
        options["fixture_dir"] = BLACK_CACHE
        args = ["-c", (SOURCES / "black_collection.py").read_text(encoding="utf-8"), json.dumps(BLACK_LOCK)]
    elif profile == RETENTION:
        args = ["-c", (SOURCES / "tmp_retention.py").read_text(encoding="utf-8")]
    else:
        args = ["-c", driver, PROFILES[profile]]
    if profile == STEPWISE:
        args.append("--stepwise-skip")
    argv = command(root, repository["docker_image"], args, timeout - 2,
                   package_root=repository["package_root"], **options)
    try:
        p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    lines = p.stdout.splitlines()
    if p.returncode == 124 or p.returncode == 137:
        return {"status": "timeout", "exit": p.returncode}
    if not lines or not lines[-1].startswith(MARKER):
        return {"status": "unusable_execution", "exit": p.returncode, "detail": (p.stdout + p.stderr)[-500:]}
    observation = json.loads(lines[-1][len(MARKER):])
    package = "flask" if profile == SUBDOMAIN else "pytest"
    module = "/".join(part for part in ("/workspace", repository["package_root"].strip("/"), package, "__init__.py") if part)
    if not isinstance(observation, dict) or observation.get("code") != p.returncode or observation.get("module") != module:
        return {"status": "unusable_execution", "exit": p.returncode}
    if profile in EXAMPLES or profile in (BLACK, RETENTION):
        if profile == BLACK:
            status = classify_black(observation)
        elif profile == RETENTION:
            status = classify_retention(observation)
        else:
            status = classify(profile, observation)
        summary = {}
        if profile == RETENTION:
            summary = {"feedback": {"expected": PUBLIC_CASES[profile], "sessions": [
                {"policy": s["policy"], "retained": s["retained"], "retained_sessions": s["retained_sessions"]}
                for s in observation["sessions"]]}}
        return {"status": status, "exit": p.returncode, "observed": observation, **summary,
                "output_tail": "\n".join(lines[:-1])[-750:]}
    if not isinstance(observation.get("internal"), list) or not isinstance(observation.get("collection"), list):
        return {"status": "unusable_execution", "exit": p.returncode}
    reports = observation["collection"]
    error = reports[0] if len(reports) == 1 and isinstance(reports[0], dict) else {}
    if p.returncode == 3 and observation["internal"] == [["IndexError", "list index out of range"]]:
        status = "reported_bug"
    elif (p.returncode == 2 and not observation["internal"]
          and error.get("node") == error.get("file") == "test_example.py" and error.get("line") == 1
          and re.match(r"^NameError:.*\bdeco\b", error.get("message") or "")):
        status = "expected_behavior"
    else:
        status = "unexpected_behavior"
    return {"status": status, "exit": p.returncode, "internal": observation["internal"],
            "collection": observation["collection"], "output_tail": "\n".join(lines[:-1])[-750:]}


def reproduction_runner(runtime, spec, repository, metadata):
    snapshot, files, base_digest = capture_public_baseline(runtime, spec, repository, metadata)
    profile = repository["public_reproduction"]
    generation = runtime.goal.generation
    root = Path(spec.workspace_root).resolve()
    baseline = None

    def run(expected, deadline, force):
        nonlocal baseline
        exclusions = runtime_excludes(runtime.context, runtime.memory_manager)
        current = {}
        if (runtime.goal.generation != generation or runtime.goal.spec != spec
                or fingerprint(root, bounded=False, exclude=exclusions, file_digests=current) != expected):
            return {"verdict": "inputs_changed"}
        with tempfile.TemporaryDirectory(dir=metadata) as directory:
            temp = Path(directory)
            if force or baseline is None or baseline["status"] in ("timeout", "unusable_execution"):
                with ZipFile(snapshot) as archive:
                    for name, digest in files.items():
                        data = archive.read(name)
                        if hashlib.sha256(data).hexdigest() != digest:
                            raise ValueError("Captured public baseline changed")
                        target = temp / "base" / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(data)
                baseline = observe(temp / "base", repository, profile, deadline)
            receipt = {"profile": profile, "baseline_sha256": base_digest, "image": repository["docker_image"],
                       "example": PROFILES[profile], "base": baseline}
            if baseline["status"] != "reported_bug":
                return {**receipt, "verdict": "baseline_not_confirmed"}
            for name, digest in current.items():
                target = temp / "current" / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(_read(root, name, digest))
            after = observe(temp / "current", repository, profile, deadline)
        if fingerprint(root, bounded=False, exclude=exclusions) != expected:
            return {"verdict": "inputs_changed"}
        verdict = {"expected_behavior": "resolved", "reported_bug": "still_reproduces"}.get(after["status"], after["status"])
        return {**receipt, "current": after, "verdict": verdict}

    return run
