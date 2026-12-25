"""Search contents with a global result budget."""
from __future__ import annotations

import base64
import json
import re
import subprocess
from pathlib import Path

from tools.paths import PathResolutionError, require_inside_sandbox

from .tool_def import MAX_RESULT_CHARS, ToolOutput


DEFAULT_LIMIT = 100
GREP_MAX_LINE_LENGTH = 1000
_IGNORED = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}


def grep(
    pattern: str,
    path: str | None = None,
    glob: str | None = None,
    ignore_case: bool = False,
    literal: bool = False,
    context: int = 0,
    limit: int | None = None,
    cwd: str | None = None,
) -> str:
    base = Path(cwd or ".").resolve()
    root = require_inside_sandbox((base / (path or ".")).resolve(), path or ".")
    if not root.exists():
        raise FileNotFoundError(f"Path not found: {root}")
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("pattern must be a non-empty string")
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("limit must be a positive integer")
    if type(context) is not int or context < 0:
        raise ValueError("context must be a non-negative integer")
    limit = DEFAULT_LIMIT if limit is None else limit

    try:
        items = _grep_rg(pattern, root, glob, ignore_case, literal, context, limit)
    except FileNotFoundError:
        items = _grep_python(pattern, root, glob, ignore_case, literal, context, limit)
    count = length = 0
    output = []
    for file, number, text, matched in items:
        if matched and count == limit:
            output.append(f"[{limit} matches limit reached]")
            break
        label = str(file.relative_to(base)) if file.is_relative_to(base) else str(file)
        separator = ":" if matched else "-"
        if len(text) > GREP_MAX_LINE_LENGTH:
            text = text[:GREP_MAX_LINE_LENGTH] + "?"
        row = f"{label}{separator}{number}{separator}{text}"
        length += len(row) + 1
        if length > MAX_RESULT_CHARS - 150:
            output.append("[Output limit reached. Narrow the search path or pattern.]")
            break
        output.append(row)
        count += int(matched)
    content = "\n".join(output) if output else "No matches found"
    if count and root.is_file():
        return ToolOutput(content, {"matched_requested_file": True})
    return content


def _text(field):
    if "text" in field:
        return field["text"]
    return base64.b64decode(field["bytes"]).decode("utf-8", errors="replace")


def _grep_rg(pattern, root, glob, ignore_case, literal, context, limit):
    # rg counts matches per file. The formatter enforces the global limit.
    cmd = ["rg", "--json", "--hidden", "--max-count", str(limit + 1)]
    for directory in sorted(_IGNORED):
        cmd.extend(("--glob", f"!**/{directory}/**"))
    if glob:
        cmd.extend(("--glob", glob))
    if ignore_case:
        cmd.append("--ignore-case")
    if literal:
        cmd.append("--fixed-strings")
    if context:
        cmd.extend(("--context", str(context)))
    cmd.extend(("--regexp", pattern, "--", str(root)))
    result = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=25)
    if result.returncode not in (0, 1):
        raise RuntimeError(f"ripgrep failed: {result.stderr.strip()}")
    return _rg_items(result.stdout)


def _rg_items(output):
    for line in output.splitlines():
        item = json.loads(line)
        if item["type"] in ("match", "context"):
            data = item["data"]
            yield Path(_text(data["path"])), data["line_number"], _text(data["lines"]).rstrip("\r\n"), item["type"] == "match"


def _grep_python(pattern, root, glob, ignore_case, literal, context, limit):
    regex = re.compile(re.escape(pattern) if literal else pattern, re.IGNORECASE if ignore_case else 0)
    files = [root] if root.is_file() else root.rglob(glob or "*")
    for path in files:
        if any(part in _IGNORED for part in path.relative_to(root).parts) or not path.is_file():
            continue
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(root):
                continue
            require_inside_sandbox(resolved, str(path))
            content = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, PathResolutionError):
            continue
        if "\0" in content:
            continue
        lines = content.split("\n")
        if content.endswith("\n"):
            lines.pop()
        selected = {}
        matches = 0
        for index, line in enumerate(lines):
            if regex.search(line):
                for adjacent in range(max(0, index - context), min(len(lines), index + context + 1)):
                    selected.setdefault(adjacent, False)
                selected[index] = True
                matches += 1
                if matches > limit:
                    break
        for index, matched in sorted(selected.items()):
            yield path, index + 1, lines[index], matched


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        try:
            print(grep(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None))
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        print("Usage: python grep.py <pattern> [path]", file=sys.stderr)
