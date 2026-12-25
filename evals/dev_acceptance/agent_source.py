"""Freeze and identify the Python agent package used by a paired worker."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


def git_source_state(root):
    """Identify the checkout at run start, including staged and untracked changes."""
    root = Path(root).resolve()
    state = {"commit": None, "dirty": None}
    if not (root / ".git").exists():
        return state
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def git(*args):
        return subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args],
                              env=env, capture_output=True, timeout=20)

    try:
        head = git("rev-parse", "--verify", "HEAD^{commit}")
        if head.returncode == 0:
            state["commit"] = head.stdout.decode("ascii").strip()
        status = git("status", "--porcelain=v1", "--untracked-files=normal")
        if status.returncode == 0:
            state["dirty"] = bool(status.stdout)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return state


def package_files(package):
    package = Path(package)
    if not all((package / name).is_file() for name in ("__init__.py", "create_agent.py", "contracts.py")):
        raise ValueError(f"expected an agent source package at {package}")
    return {p.relative_to(package).as_posix(): p.read_bytes().replace(b"\r\n", b"\n")
            for p in sorted(package.rglob("*.py"))
            if "tests" not in p.relative_to(package).parts[:-1]}


def identity(files):
    hashes = {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}
    digest = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    return {"sha256": digest, "files": hashes}


def freeze_package(package, directory):
    files = package_files(package)
    dest = directory / "agent"
    dest.mkdir(parents=True)
    for name, content in files.items():
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return identity(files)


def activate_package(package, expected):
    # Called only in a fresh worker before imports of any agent submodule.
    package = Path(package).resolve()
    actual = identity(package_files(package))["sha256"]
    if actual != expected:
        raise ValueError("agent snapshot differs from the experiment manifest")
    sys.path.insert(0, str(package.parent))
    import agent
    if Path(agent.__file__).resolve() != package / "__init__.py":
        raise RuntimeError("worker already imported a different agent package")
    return actual
