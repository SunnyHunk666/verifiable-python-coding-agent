"""Bounded session-local reuse for identical Python verification requests."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys

_IGNORED_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".openclaw", "_scratch", "node_modules"}


def runtime_excludes(context, memory_manager) -> tuple[Path, ...]:
    return (memory_manager.index_path, memory_manager.history_dir, memory_manager.topics_dir,
            *context.get("verification_checkpoint_files", ()))


def fingerprint(root: Path, *, bounded: bool = True, exclude: tuple[Path, ...] = (),
                file_digests: dict[str, str] | None = None) -> str | None:
    """Fingerprint readable workspace inputs without following links.

    This covers local workspace inputs and process environment, not remote services
    or arbitrary dependencies outside the workspace. Such checks should use force.
    A supplied file_digests map is usable only when the fingerprint succeeds.
    """
    root = root.resolve()
    digest = hashlib.sha256()
    total = count = 0
    excluded = {p.absolute() for p in exclude}
    try:
        executable = shutil.which("python")
        if not executable or (os.name == "nt" and not executable.lower().endswith(".exe")):
            executable = sys.executable
        stat = Path(executable).stat()
        digest.update(json.dumps([str(root), executable, stat.st_size, stat.st_mtime_ns,
                                  sorted(os.environ.items())], ensure_ascii=True).encode())

        def walk_error(error):
            raise error

        for folder, directories, files in os.walk(root, onerror=walk_error):
            directory = Path(folder)
            directories[:] = sorted(d for d in directories if d not in _IGNORED_DIRS and directory / d not in excluded)
            if any((Path(folder) / d).is_symlink() or (Path(folder) / d).resolve().parent != Path(folder).resolve()
                   for d in directories):
                return None
            for name in sorted(files):
                path = Path(folder) / name
                rel = path.relative_to(root).as_posix()
                if path in excluded or rel == "memory/short_term/session.jsonl":
                    continue  # Agent transcript changes after every tool result.
                if path.is_symlink() or path.resolve().parent != Path(folder).resolve():
                    return None
                before = path.stat()
                count += 1
                total += before.st_size
                if bounded and (count > 5000 or total > 64 * 1024 * 1024):
                    return None
                digest.update(rel.encode("utf-8"))
                digest.update(b"\0")
                file_digest = hashlib.sha256() if file_digests is not None else None
                with path.open("rb") as stream:
                    while block := stream.read(65536):
                        digest.update(block)
                        if file_digest is not None:
                            file_digest.update(block)
                after = path.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    return None
                if file_digests is not None and file_digest is not None:
                    file_digests[rel] = file_digest.hexdigest()
                digest.update(b"\0")
        return digest.hexdigest()
    except (OSError, ValueError):
        return None


def target_key(root: Path, paths: list[str]) -> tuple[str, ...]:
    # Empty is the whole-suite request; never infer coverage between different targets.
    keys = []
    for target in paths:
        path, separator, node = target.partition("::")
        keys.append(os.path.normcase(str((root / path).resolve())) + separator + node)
    return tuple(keys)
