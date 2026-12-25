"""Offline Docker commands for repository evaluation."""

from pathlib import Path, PurePosixPath
import subprocess
from tools.execution.docker_runtime import docker_executable, mount as _mount


def local_image_id(image: str) -> str:
    result = subprocess.run([docker_executable(), "image", "inspect", "--format", "{{.Id}}", "--", image],
                            check=True, capture_output=True, text=True, timeout=15)
    return result.stdout.strip()


def command(workspace: Path, image: str, python_args: list[str], timeout: int, *,
            build_dir: Path | None = None, package_root: str = ".", verbose_timeout: bool = False,
            fixture_dir: Path | None = None, test_copy: tuple[Path, Path] | None = None) -> list[str]:
    package = PurePosixPath(package_root)
    if package.is_absolute() or ".." in package.parts or "\\" in package_root:
        raise ValueError("Docker package import root must be inside the workspace.")
    import_path = PurePosixPath("/workspace") / package
    argv = [
        docker_executable(), "run", "--rm", "--pull", "never", "--network", "none",
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--tmpfs", "/tmp:rw,nodev,nosuid,size=64m", "--workdir", "/workspace",
        "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "PYTHONPYCACHEPREFIX=/tmp/pycache",
        "--env", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", "--env", f"PYTHONPATH={import_path}",
        "--mount", _mount(workspace, "/workspace", readonly=True),
    ]
    if test_copy is not None:
        copy, original = test_copy
        relative = original.resolve(strict=True).relative_to(workspace.resolve())
        argv.extend(("--mount", _mount(copy, "/workspace/" + relative.as_posix(), readonly=True)))
    if fixture_dir is not None:
        argv.extend(("--mount", _mount(fixture_dir, "/fixtures", readonly=True)))
    if build_dir is not None:
        if build_dir.resolve().is_relative_to(workspace.resolve()):
            raise ValueError("Build output must be outside the mounted workspace.")
        argv.extend(("--mount", _mount(build_dir, "/build", readonly=False)))
    # Bound the container even if the host worker is killed before docker exits.
    timeout_options = ["--verbose"] if verbose_timeout else []
    return argv + ["--entrypoint", "/usr/bin/timeout", image, *timeout_options,
                   "--signal=KILL", str(timeout), "python", *python_args]


def boundary_probe(folder: Path, image: str) -> None:
    workspace = folder / "workspace"
    workspace.mkdir(parents=True)
    private = folder / "mock-reference.txt"
    private.write_text("synthetic reference", encoding="utf-8")
    (workspace / "probe_module.py").write_text("VALUE = 7\n", encoding="utf-8")
    (workspace / "probe.py").write_text(
        "from pathlib import Path\nfrom probe_module import VALUE\nassert VALUE == 7\n"
        f"for path in ['/mock-reference.txt', '/workspace/../mock-reference.txt', {str(private.resolve())!r}]:\n"
        "    try:\n        Path(path).read_bytes()\n"
        "    except (FileNotFoundError, PermissionError):\n        continue\n"
        "    raise AssertionError(f'External reference readable: {path}')\n"
        "Path('/tmp/probe-output.txt').write_text('temporary output')\n",
        encoding="utf-8",
    )
    subprocess.run(command(workspace, image, ["probe.py"], 15), check=True, timeout=25)
