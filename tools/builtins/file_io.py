"""Atomic writes shared by the file editing tools."""
from bisect import bisect_left
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile


LINE_ENDING = re.compile(r"\r\n?|\n")


def replace_file(path: Path, original: bytes | None, replacement: bytes) -> dict:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".edit-", delete=False) as temp:
            temp_path = Path(temp.name)
            temp.write(replacement)
        if original is None:
            # Linking the staged file publishes it only if the destination is still absent.
            if os.name == "nt":
                temp_path.rename(path)
            else:
                os.link(temp_path, path)
        else:
            with path.open("r+b") as current:
                if current.read() != original:
                    raise ValueError(f"{path} changed during the write. Read the file again before retrying.")
            shutil.copymode(path, temp_path)
            temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return {"path": str(path), "before": hashlib.sha256(original).hexdigest() if original is not None else None,
            "after": hashlib.sha256(replacement).hexdigest()}


def render_replacements(raw, content, spans, path):
    # Track the extra CR characters so normalized match offsets map back to the original.
    crlf_offsets = []
    for match in re.finditer(r"\r\n", raw):
        crlf_offsets.append(match.start() - len(crlf_offsets))
    first_ending = LINE_ENDING.search(raw)
    default_ending = first_ending.group() if first_ending else "\n"

    chunks = []

    def append(chunk):
        if chunk:
            # Keep two separate newlines if an edit brings a bare CR next to LF.
            if chunks and chunks[-1].endswith("\r") and chunk.startswith("\n"):
                chunks.append("\n")
            chunks.append(chunk)

    previous_end = raw_end = 0
    lines_added = lines_removed = 0
    for start, end, new in spans:
        if start < previous_end:
            raise ValueError(f"Overlapping replacements in {path}.")
        raw_start = start + bisect_left(crlf_offsets, start)
        append(raw[raw_end:raw_start])
        raw_end = end + bisect_left(crlf_offsets, end)
        old = content[start:end]
        if old == new:
            append(raw[raw_start:raw_end])
        else:
            old_endings = LINE_ENDING.findall(raw[raw_start:raw_end])
            next_ending = LINE_ENDING.search(raw, raw_end)
            fallback = next_ending.group() if next_ending else default_ending
            if old_endings:
                fallback = old_endings[-1]
            new_lines = new.split("\n")
            for i, line in enumerate(new_lines[:-1]):
                append(line)
                append(old_endings[i] if i < len(old_endings) else fallback)
            append(new_lines[-1])
            delta = new.count("\n") - old.count("\n")
            lines_added += max(0, delta)
            lines_removed += max(0, -delta)
        previous_end = end
    append(raw[raw_end:])
    return "".join(chunks), lines_added, lines_removed
