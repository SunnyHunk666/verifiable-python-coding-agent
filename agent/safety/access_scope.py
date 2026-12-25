"""Workspace path and read/write scope checks for agent tasks."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def is_test_path(path: Path, root: Path) -> bool:
    rel = path.relative_to(root)
    return (any(part in ("tests", "test") for part in rel.parts[:-1])
            or path.name.startswith("test_") and path.suffix == ".py"
            or path.name.endswith("_test.py"))


@dataclass(frozen=True)
class AccessScope:
    root: Path
    read: tuple[str, ...] = (".",)
    write: tuple[str, ...] = ()
    tests_only: bool = False
    file_policy: Any = None
    exact_write_files: bool = False

    def __post_init__(self):
        object.__setattr__(self, "root", Path(self.root).resolve())
        for raw in (*self.read, *self.write):
            if not raw or any(c in raw for c in "*?\x00"):
                raise ValueError("scope requires literal non-empty paths")
            self.resolve(raw)

    def resolve(self, raw: str, cwd: Path | None = None) -> Path:
        path = Path(raw)
        resolved = (path if path.is_absolute() else (cwd or self.root) / path).resolve()
        if not _inside(resolved, self.root):
            raise ValueError("path escapes workspace")
        return resolved

    def permits(self, path: Path, *, write: bool) -> bool:
        if not _inside(path, self.root):
            return False
        if write and self.file_policy is not None and not self.file_policy.allows_write(path.relative_to(self.root)):
            return False
        # A task cannot alter its own configuration, VCS metadata or credentials.
        if write and any(part in (".git", ".env", ".ssh", ".openclaw")
                         for part in path.relative_to(self.root).parts):
            return False
        if write and path.name.startswith(".env."):
            return False
        roots = self.write if write else self.read
        if write and self.exact_write_files:
            allowed = not path.is_dir() and any(path == self.root / raw for raw in roots)
        else:
            allowed = any(_inside(path, self.resolve(raw)) for raw in roots)
        return allowed and (not write or not self.tests_only or is_test_path(path, self.root))
