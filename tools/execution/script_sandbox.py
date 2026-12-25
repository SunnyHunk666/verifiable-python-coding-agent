"""Bounded isolated execution of a registered ordinary Python script.

Only trusted, source-only Python projects with a preloaded pinned image are
supported. No shell, dependency installation, host secrets or live mounts.
"""
from dataclasses import dataclass, asdict
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import tempfile
import threading
import time
from uuid import uuid4

from tools.execution.docker_runtime import docker_executable, local_image_id, mount, require_local_docker, pinned_docker_env
from tools.verification.verification_cache import fingerprint

MAX_OUTPUT = 64 * 1024
MAX_SOURCE = 16 * 1024 * 1024
TEST_CONFIGS = {"pytest.ini", "pyproject.toml", "setup.cfg"}


@dataclass(frozen=True)
class ProjectRuntimeProfile:
    entrypoint: str
    image_id: str
    arguments: tuple[str, ...] = ()
    timeout: int = 15
    execution_mode: str = "script"

    def __post_init__(self):
        path = PurePosixPath(self.entrypoint) if isinstance(self.entrypoint, str) else PurePosixPath(".")
        if (not isinstance(self.entrypoint, str) or path.as_posix() != self.entrypoint or path.suffix != ".py"
                or path.is_absolute() or PureWindowsPath(self.entrypoint).anchor or "\\" in self.entrypoint
                or any(part.startswith(".") or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]*", part)
                       for part in path.parts)
                or not isinstance(self.image_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image_id)
                or not isinstance(self.arguments, tuple) or len(self.arguments) > 16
                or any(not isinstance(a, str) or len(a) > 256 or "\x00" in a for a in self.arguments)
                or type(self.timeout) is not int or not 3 <= self.timeout <= 30 or self.execution_mode != "script"):
            raise ValueError("Invalid registered Python script runtime profile")

    def to_dict(self):
        return {**asdict(self), "arguments": list(self.arguments)}

    @property
    def identity(self):
        return sha256(json.dumps(self.to_dict(), sort_keys=True).encode()).hexdigest()

    def validate_workspace(self, root):
        root = Path(root).resolve()
        path = root / self.entrypoint
        if path.resolve() != path or not path.is_file() or not path.is_relative_to(root):
            raise ValueError("Registered entrypoint must be an existing regular Python file in the workspace")


def script_inputs(root, exclude):
    files = {}
    digest = fingerprint(root, bounded=True, exclude=exclude, file_digests=files)
    if digest is None:
        raise ValueError("Workspace is not stable or exceeds the bounded snapshot budget")
    selected = {n: d for n, d in files.items() if not any(p.startswith(".") for p in Path(n).parts)
                and (Path(n).suffix == ".py" or n in TEST_CONFIGS)
                and not any(p in ("memory", "venv", "node_modules", "_scratch") for p in Path(n).parts)}
    return digest, selected


def _copy_inputs(root, dest, files):
    total = 0
    for name, digest in files.items():
        src = root / name
        if src.resolve() != src or not src.is_file():
            raise ValueError("Workspace input changed while copying")
        with src.open("rb") as stream:
            content = stream.read(MAX_SOURCE - total + 1)
        total += len(content)
        if total > MAX_SOURCE or sha256(content).hexdigest() != digest:
            raise ValueError("Source snapshot changed or exceeds 16 MiB")
        out = dest / name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(content)


def docker_argv(workspace, profile, name, python_args, timeout, *, endpoint=None):
    prefix = [docker_executable(), "--host", endpoint] if endpoint else [docker_executable()]
    return [*prefix, "run", "--rm", "--name", name, "--pull", "never", "--network", "none",
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "1000:1000",
            "--cpus", "1", "--memory", "256m", "--pids-limit", "64", "--tmpfs", "/tmp:rw,nodev,nosuid,size=64m,mode=1777",
            "--workdir", "/workspace", "--env", "HOME=/tmp", "--env", "PYTHONPYCACHEPREFIX=/tmp/pycache",
            "--env", "PYTHONPATH=/workspace", "--env", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
            "--mount", mount(workspace, "/workspace", readonly=True),
            "--entrypoint", "/usr/bin/timeout", profile.image_id, "--signal=KILL", str(timeout), "python", *python_args]


def _bounded_process(argv, name, timeout):
    """Bound both wall time and collected output, then clean only our named container."""
    out = [bytearray(), bytearray()]
    exceeded = threading.Event()
    process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=pinned_docker_env())

    def consume(stream, buf):
        try:
            while chunk := stream.read(4096):
                if len(buf) + len(chunk) > MAX_OUTPUT:
                    exceeded.set()
                if len(buf) < MAX_OUTPUT:
                    buf.extend(chunk[:MAX_OUTPUT - len(buf)])
        except OSError:
            pass

    threads = [threading.Thread(target=consume, args=(stream, buf), daemon=True)
               for stream, buf in zip((process.stdout, process.stderr), out)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + timeout + 4
    forced = None
    try:
        while process.poll() is None:
            if exceeded.is_set() or time.monotonic() >= deadline:
                forced = "output_limit" if exceeded.is_set() else "timeout"
                process.kill()
                break
            time.sleep(0.05)
        process.wait(timeout=3)
    finally:
        if process.poll() is None:
            process.kill()
        # Never remove any container other than the generated name for this run.
        try:
            prefix = argv[:argv.index("run")]
            cleaned = subprocess.run([*prefix, "rm", "-f", name], capture_output=True, timeout=4, env=pinned_docker_env())
            if cleaned.returncode and b"No such container" not in cleaned.stderr:
                forced = "cleanup_unconfirmed"
        except (OSError, subprocess.TimeoutExpired):
            forced = "cleanup_unconfirmed"
        for thread in threads:
            thread.join(timeout=1)
        for stream in (process.stdout, process.stderr):
            stream.close()
    return process.returncode, *(bytes(buf).decode("utf-8", errors="replace") for buf in out), forced or ("output_limit" if exceeded.is_set() else None)


def _classify(code, stderr, forced):
    if forced:
        return forced
    if code == 0:
        return "passed"
    if code in (124, 137, -9):
        return "timeout_or_terminated"
    if code is None or code < 0 or code >= 124:
        return "environment_blocked"
    if re.search(r"(?:ModuleNotFoundError|FileNotFoundError|PermissionError):|Read-only file system", stderr):
        return "environment_blocked"
    return "script_failed"


def execute_script(root, profile, exclude=(), *, deadline=None, python_args=None):
    """Host entry point. python_args is internal-only for registered pytest checks."""
    start = time.monotonic()
    row = {"profile": profile.identity, "image_id": profile.image_id, "exit_code": None,
           "stdout": "", "stderr": "", "workspace": None, "status": "environment_blocked"}
    try:
        root = Path(root).resolve()
        profile.validate_workspace(root)
        endpoint = require_local_docker()
        if local_image_id(profile.image_id, endpoint=endpoint) != profile.image_id:
            raise ValueError("Pinned local Docker image is unavailable")
        digest, sources = script_inputs(root, exclude)
        if profile.entrypoint not in sources:
            raise ValueError("Registered entrypoint is not in the source snapshot")
        row["workspace"] = digest
        with tempfile.TemporaryDirectory(prefix="openclaw-script-") as folder:
            workspace = Path(folder).resolve()
            if workspace.is_relative_to(root):
                raise ValueError("Sandbox copy must be outside the live workspace")
            _copy_inputs(root, workspace, sources)
            # Do not lazily import the Agent/model package between input
            # fingerprints: its initialization may load environment variables.
            timeout = profile.timeout if deadline is None else min(profile.timeout, int(deadline - time.monotonic()))
            if timeout < 3:
                raise ValueError("Insufficient remaining time to start a container command")
            name = "openclaw-script-" + uuid4().hex
            args = [profile.entrypoint, *profile.arguments] if python_args is None else python_args
            code, stdout, stderr, forced = _bounded_process(docker_argv(workspace, profile, name, args, timeout, endpoint=endpoint), name, timeout)
            row.update(exit_code=code, stdout=stdout, stderr=stderr, status=_classify(code, stderr, forced))
        if fingerprint(root, bounded=True, exclude=exclude) != digest:
            row.update(status="inputs_changed")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        details = getattr(exc, "stderr", None)
        if isinstance(details, bytes):
            details = details.decode("utf8", errors="replace")
        row["stderr"] = (details or str(exc))[-2000:]
        row["status"] = "environment_blocked"
    row["duration_ms"] = round((time.monotonic() - start) * 1000, 2)
    return row
