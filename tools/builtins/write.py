"""写入文件工具"""

from __future__ import annotations

from pathlib import Path

from tools.paths import require_inside_sandbox

from .file_io import LINE_ENDING, render_replacements, replace_file
from .languages import check_syntax
from .tool_def import ToolOutput


def write_file(path: str, content: str, cwd: str | None = None) -> str:
    """
    写入内容到文件。自动创建父目录。

    Args:
        path: 文件路径（相对或绝对）
        content: 要写入的内容
        cwd: 工作目录

    Returns:
        成功消息

    Raises:
        ValueError: 内容未通过语法检查（该扩展名可进程内校验时）
    """
    if cwd:
        file_path = Path(cwd) / path
    else:
        file_path = Path(path)

    file_path = require_inside_sandbox(file_path.resolve(), path)

    # 语法门禁：拦在落盘之前。
    # 抛 ValueError 而非直接返回错误串 —— executor 会把它转成
    # is_error 的工具结果回传 LLM，agent 能拿到具体行号并重试。
    check = check_syntax(path, content)
    if not check.ok:
        raise ValueError(f"语法错误，未写入 {path}: {check.message}")

    original = file_path.read_bytes() if file_path.exists() else None
    if original is not None:
        try:
            raw = original.decode("utf-8")
        except UnicodeDecodeError:
            pass  # A whole-file write may replace non-UTF-8 content.
        else:
            old = LINE_ENDING.sub("\n", raw)
            new = LINE_ENDING.sub("\n", content)
            if old == new:
                return ToolOutput(f"No changes made to {path}.", {"unchanged": True})
            content, _, _ = render_replacements(raw, old, [(0, len(old), new)], path)

    file_path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    change = replace_file(file_path, original, data)
    return ToolOutput(f"Successfully wrote {len(data)} bytes to {path}", {"file_change": change})


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 2:
        try:
            result = write_file(sys.argv[1], sys.argv[2])
            print(result)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        print("Usage: python write.py <file_path> <content>", file=sys.stderr)
