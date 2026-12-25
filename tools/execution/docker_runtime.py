"""Shared, local-only Docker primitives. No image pull or arbitrary shell."""
from pathlib import Path
import os
import shutil
import subprocess


def docker_executable() -> str:
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError("Docker is required for isolated execution.")
    return str(Path(docker).resolve())


def _local_endpoint(endpoint):
    return endpoint.startswith("unix:///") or endpoint.startswith("npipe:////./pipe/")


def require_local_docker() -> str:
    """Reject remote Docker contexts before any workspace execution."""
    host = os.environ.get("DOCKER_HOST", "").strip()
    if host and not _local_endpoint(host):
        raise ValueError("Remote Docker endpoints are not supported for script diagnosis")
    result = subprocess.run([docker_executable(), "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                            check=True, capture_output=True, text=True, timeout=5)
    endpoint = host or result.stdout.strip()
    if not _local_endpoint(endpoint):
        raise ValueError("A local Unix socket or Windows Docker pipe is required")
    return endpoint


def pinned_docker_env():
    return {key: val for key, val in os.environ.items()
            if key not in {"DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"}}


def local_image_id(image: str, *, endpoint=None) -> str:
    prefix = [docker_executable(), "--host", endpoint] if endpoint else [docker_executable()]
    result = subprocess.run([*prefix, "image", "inspect", "--format", "{{.Id}}", "--", image],
                            check=True, capture_output=True, text=True, timeout=10,
                            env=pinned_docker_env() if endpoint else None)
    return result.stdout.strip()


def mount(source: Path, target: str, *, readonly: bool) -> str:
    path = str(source.resolve(strict=True))
    if any(char in path for char in ',\r\n"'):
        raise ValueError("Docker bind mount path contains an unsupported character.")
    return f"type=bind,source={path},target={target}" + (",readonly" if readonly else "")
