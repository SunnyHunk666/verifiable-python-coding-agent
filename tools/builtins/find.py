"""Find matching files recursively under the selected directory."""
from __future__ import annotations

from pathlib import Path

from tools.paths import PathResolutionError, require_inside_sandbox

from .tool_def import MAX_RESULT_CHARS


DEFAULT_LIMIT = 1000
_IGNORED = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}


def find(
    pattern: str,
    path: str | None = None,
    limit: int | None = None,
    cwd: str | None = None,
) -> str:
    base = Path(cwd or ".").resolve()
    root = require_inside_sandbox((base / (path or ".")).resolve(), path or ".")
    if not root.exists():
        raise FileNotFoundError(f"Path not found: {root}")
    if not root.is_dir():
        raise ValueError(f"Not a directory: {root}")
    if not isinstance(pattern, str) or not pattern or Path(pattern).is_absolute() or ".." in Path(pattern).parts:
        raise ValueError("pattern must be a relative glob")
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("limit must be a positive integer")
    limit = DEFAULT_LIMIT if limit is None else limit

    results = []
    seen = set()
    length = 0
    for candidate in root.rglob(pattern):
        relative = candidate.relative_to(root)
        if any(part in _IGNORED for part in relative.parts) or not candidate.is_file() or relative in seen:
            continue
        try:
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root):
                continue
            require_inside_sandbox(resolved, str(candidate))
        except (OSError, PathResolutionError):
            continue
        if len(results) == limit:
            results.append(f"[{limit} results limit reached]")
            break
        line = str(candidate.relative_to(base)) if candidate.is_relative_to(base) else str(candidate)
        length += len(line) + 1
        if length > MAX_RESULT_CHARS - 150:
            results.append("[Output limit reached. Narrow the search path or glob.]")
            break
        seen.add(relative)
        results.append(line)
    return "\n".join(results) if results else "No files found matching pattern"


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        try:
            print(find(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None))
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        print("Usage: python find.py <pattern> [path]", file=sys.stderr)
