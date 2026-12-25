"""编辑文件工具 - 精确文本替换"""

from __future__ import annotations

from os.path import commonprefix
from pathlib import Path

from tools.paths import require_inside_sandbox

from .languages import check_syntax
from .file_io import LINE_ENDING, render_replacements, replace_file


def edit_file(
    path: str,
    old_text: str | None = None,
    new_text: str | None = None,
    cwd: str | None = None,
    *,
    replacements: list[dict[str, str]] | None = None,
) -> dict:
    """Replace one or more non-overlapping matches in the original UTF-8 file."""
    if replacements is None:
        replacements = [{"old_text": old_text, "new_text": new_text}]
    elif old_text is not None or new_text is not None:
        raise ValueError("Pass old_text and new_text or replacements.")
    if not isinstance(replacements, list) or not replacements:
        raise ValueError("replacements must be a non-empty list.")

    if cwd:
        file_path = Path(cwd) / path
    else:
        file_path = Path(path)

    file_path = require_inside_sandbox(file_path.resolve(), path)

    if not file_path.exists():
        raise FileNotFoundError(f"File not found: {path}")

    original = file_path.read_bytes()
    raw = original.decode("utf-8")
    content = LINE_ENDING.sub("\n", raw)
    spans = []
    for index, replacement in enumerate(replacements, 1):
        if not isinstance(replacement, dict) or replacement.keys() != {"old_text", "new_text"}:
            raise ValueError(f"Replacement {index} requires old_text and new_text.")
        old, new = replacement["old_text"], replacement["new_text"]
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise ValueError(f"Replacement {index} requires non-empty old_text and string new_text.")
        old, new = LINE_ENDING.sub("\n", old), LINE_ENDING.sub("\n", new)
        start = content.find(old)
        if start == -1:
            raise ValueError(f"Could not find the exact text in {path} for replacement {index}.")
        if content.find(old, start + 1) != -1:
            raise ValueError(f"Found multiple occurrences in {path} for replacement {index}. Use more context.")
        spans.append((start, start + len(old), new))

    spans.sort()
    new_raw, lines_added, lines_removed = render_replacements(raw, content, spans, path)
    new_content = LINE_ENDING.sub("\n", new_raw)
    if content == new_content:
        raise ValueError(f"No changes made to {path}.")

    # 语法门禁：检查「改完之后」的整份内容，而不是只检查 new_text。
    # 理由：替换本身可能合法，但和上下文拼起来就坏了
    # （比如删了个闭合括号、把代码插进了错误的缩进层级）。
    check = check_syntax(path, new_content)
    if not check.ok:
        raise ValueError(f"语法错误，未修改 {path}: {check.message}")

    change = replace_file(file_path, original, new_raw.encode("utf-8"))
    return {
        "file_change": change,
        "message": f"Successfully replaced text in {path}",
        "first_changed_line": commonprefix((content, new_content)).count("\n") + 1,
        "lines_added": lines_added,
        "lines_removed": lines_removed,
    }


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 3:
        try:
            result = edit_file(sys.argv[1], sys.argv[2], sys.argv[3])
            print(result)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        print("Usage: python edit.py <file_path> <old_text> <new_text>", file=sys.stderr)
