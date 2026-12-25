"""读取文件工具"""

from __future__ import annotations

import os
from pathlib import Path

from tools.paths import require_inside_sandbox
from .tool_def import MAX_RESULT_CHARS, ToolOutput


DEFAULT_MAX_BYTES = 30 * 1024  # 30KB


def _path_hints(path: str) -> list[str]:
    """针对可判定的路径错误给出提示。**只陈述事实，不猜模型意图。**

    为什么需要（实测 5787）：agent 调 read("/tmp/r620.py") 拿到的报错只有
    "File not found: /tmp/r620.py"，它以为是自己参数不对，把 limit 从 155
    改成 160 又试了一遍 —— 同一个不存在的路径失败了两次。根因不是模型笨，
    是报错没告诉它「当前是 Windows 环境，/tmp 这种 Unix 路径根本不存在」。

    这里的判断都是确定性的，没有靠猜：
      - os.name == "nt" 且路径以 / 开头 → Windows 上解析成 <盘符>:\\tmp\\...，
        必然不是模型想要的位置
      - http(s):// 前缀 → 那是 URL，不是文件路径
    """
    hints: list[str] = []
    normalized = path.replace("\\", "/")

    if os.name == "nt" and normalized.startswith("/") and not normalized.startswith("//"):
        hints.append(
            "该路径以 '/' 开头，是 Unix 绝对路径；当前是 Windows 环境，"
            "不存在这个位置。请改用相对路径（相对于工作目录）"
            "或 Windows 绝对路径（如 D:\\\\dir\\\\file.py）。"
        )

    if normalized.startswith(("http://", "https://")):
        hints.append(
            "这是 URL 而不是文件路径。read 只能读本地文件，"
            "要获取网页内容请用 search 工具。"
        )

    return hints


def _not_found_message(path: str, resolved: Path) -> str:
    """构造「文件不存在」的报错。

    比原版多给两样东西，都是模型当前拿不到、但判断下一步必需的信息：
      1. resolved —— 工具到底把它解析成了哪个绝对路径。原先只回显原始入参，
         模型无从知道 cwd 是什么、相对路径被拼到了哪。
      2. hints —— 可判定的错误类型提示（见 _path_hints）。

    成本：一条报错文案变长几十字节。
    收益：模型少一轮「换个参数再试」的无效 ReAct。
    """
    lines = [
        f"File not found: {path}",
        f"  解析为: {resolved}",
        f"  工作目录: {Path.cwd()}",
    ]
    lines.extend(f"  提示: {h}" for h in _path_hints(path))
    return "\n".join(lines)


def read_file(
    path: str,
    offset: int | None = None,
    limit: int | None = None,
    cwd: str | None = None,
    *,
    column: int = 1,
) -> str:
    """
    读取文件内容。

    Args:
        path: 文件路径（相对或绝对）
        offset: 起始行号（1-indexed）
        limit: 最大读取行数
        cwd: 工作目录

    Returns:
        文件内容文本
    """
    if cwd:
        file_path = Path(cwd) / path
    else:
        file_path = Path(path)

    # 转换成绝对路径，并做评测沙盒的越界检查（未设置根目录时无动作）。
    # 8987 的教训：只拦 bash 不拦 read，agent 照样能读 site-packages，
    # 甚至据此把错误版本当成基准。
    file_path = require_inside_sandbox(file_path.resolve(), path)

    if not file_path.exists():
        raise FileNotFoundError(_not_found_message(path, file_path))

    if not file_path.is_file():
        raise ValueError(f"Not a file: {path}（解析为: {file_path}）")

    for name, value in (("offset", offset), ("limit", limit), ("column", column)):
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError(f"{name} must be a positive integer")
    if column is None:
        raise ValueError("column must be a positive integer")

    content = file_path.read_text(encoding="utf-8")
    lines = content.split("\n")
    total_lines = len(lines)

    # 应用 offset (1-indexed 转 0-indexed)
    start_line = max(0, (offset or 1) - 1)

    if start_line >= total_lines:
        raise ValueError(f"Offset {offset} is beyond end of file ({total_lines} lines total)")

    # 应用 limit
    if limit is not None:
        end_line = min(start_line + limit, total_lines)
    else:
        end_line = total_lines

    if column > len(lines[start_line]) + 1:
        raise ValueError(f"Column {column} is beyond line {start_line + 1}")
    selected_lines = lines[start_line:end_line]
    selected_lines[0] = selected_lines[0][column - 1:]
    result = "\n".join(selected_lines)

    # Leave space for the footer under the executor's own character limit.
    truncated = result[:MAX_RESULT_CHARS - 250].encode("utf-8")[:DEFAULT_MAX_BYTES].decode("utf-8", errors="ignore")
    next_offset = end_line + 1 if end_line < total_lines else None
    next_column = 1
    if len(truncated) < len(result):
        last_newline = result.rfind("\n", 0, len(truncated) + 1)
        if last_newline >= 0:
            result = truncated[:last_newline]
            next_offset = start_line + result.count("\n") + 2
        else:
            result = truncated
            next_offset = start_line + 1
            next_column = column + len(truncated)
    if next_offset is not None:
        continuation = f"offset={next_offset}"
        if next_column != 1:
            continuation += f", column={next_column}"
        return ToolOutput(f"{result}\n\n[Use {continuation} to continue.]",
                          {"next_offset": next_offset, "next_column": next_column})

    return result


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        try:
            content = read_file(sys.argv[1])
            print(content)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        print("Usage: python read.py <file_path>", file=sys.stderr)
