"""工具定义 - 简单的工具描述格式"""

from __future__ import annotations

from typing import Any, Callable, List

# ---------------------------------------------------------------------------
# 并行执行级别常量
# ---------------------------------------------------------------------------

PARALLEL_SAFE = "safe"           # 纯只读，无副作用，可任意并行
PARALLEL_CAUTION = "caution"     # 只读但有资源竞争（如网络调用），可并行需限流
PARALLEL_EXCLUSIVE = "exclusive" # 有副作用，必须串行，排在 safe/caution 之后


MAX_RESULT_CHARS = 12000


class ToolOutput(str):
    """字符串结果 + 结构化 metadata。

    为什么是 str 子类而不是 dict：工具结果最终要原样喂给 LLM，改成 dict
    会让模型看到一层 JSON 包装，而且大量测试/调用方按字符串断言会全挂。
    子类对 LLM 和现有代码都还是普通字符串，只在执行器里多带一份事实
    （比如 run_tests 的 test_ok），供 trace / 指标使用。
    """

    def __new__(cls, content: str, metadata: dict | None = None) -> "ToolOutput":
        obj = super().__new__(cls, content)
        obj.metadata = metadata or {}
        return obj


class Tool:
    """简单工具定义

    Attributes:
        name: 工具名（LLM 看到的名字）
        description: 工具描述（注入 function calling 的 description）
        parameters: JSON Schema 参数定义
        fn: 实际执行的 Python 函数
        parallelism: 并行级别 —
            "safe"      纯只读，可任意并行（read/grep/find/ls）
            "caution"   只读但有外部依赖，可并行但需限流（search）
            "exclusive" 有副作用，必须串行且在 safe/caution 之后（write/edit/bash）
        timeout: 单次执行的超时（秒）。None 表示用 executor 的默认值。
            存在的理由：executor 的 PER_CALL_TIMEOUT 是 30s，而跑一次测试
            轻易就超过它 —— 超时抛的是 TimeoutError，LLM 看到的是
            「工具超时」而不是「测试失败」，反馈循环立刻失真。
            需要长时间的工具（run_tests）必须能把预算说清楚。
    """

    def __init__(
        self,
        name: str,
        description: str,
        parameters: dict,
        fn: Callable,
        parallelism: str = PARALLEL_SAFE,
        timeout: int | None = None,
    ):
        self.name = name
        self.description = description
        self.parameters = parameters
        self.fn = fn
        self.parallelism = parallelism
        self.timeout = timeout

    def to_llm_format(self) -> dict:
        """转换为 LLM API 格式（OpenAI/Anthropic 通用）"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def execute(self, **kwargs) -> Any:
        """执行工具"""
        return self.fn(**kwargs)


# 内置工具列表
def get_builtin_tools() -> List[Tool]:
    """获取所有内置工具"""
    from .read import read_file
    from .write import write_file
    from .edit import edit_file
    from .bash import bash, get_bash_description as bash_get_description, DEFAULT_TIMEOUT as BASH_DEFAULT_TIMEOUT
    from .grep import grep
    from .find import find
    from .ls import ls
    from .search import search

    return [
        Tool(
            name="read",
            description="Read file contents. Use offset/limit for large files. Relative paths resolve against the working directory.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path (absolute or relative to working directory)"},
                    "offset": {"type": "integer", "description": "Start line (1-indexed)"},
                    "limit": {"type": "integer", "description": "Max lines to read"},
                    "column": {"type": "integer", "minimum": 1,
                               "description": "Start column on the offset line when continuing a long line"},
                },
                "required": ["path"],
            },
            fn=read_file,
            parallelism=PARALLEL_SAFE,
        ),
        Tool(
            name="write",
            description="Write content to a file. Creates parent directories automatically. Relative paths resolve against the working directory.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path (absolute or relative to working directory)"},
                    "content": {"type": "string", "description": "Content to write"},
                },
                "required": ["path", "content"],
            },
            fn=write_file,
            parallelism=PARALLEL_EXCLUSIVE,
        ),
        Tool(
            name="edit",
            description=("Replace exact text in one existing file. Use old_text/new_text for one change "
                         "or replacements for several changes checked together before any write. "
                         "Each old_text must uniquely match the original file. Relative paths resolve against the working directory."),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path (absolute or relative to working directory)"},
                    "old_text": {"type": "string", "minLength": 1, "description": "Exact text to find"},
                    "new_text": {"type": "string", "description": "Replacement text"},
                    "replacements": {
                        "type": "array", "minItems": 1,
                        "description": "Non-overlapping substitutions matched against the original file",
                        "items": {
                            "type": "object",
                            "properties": {
                                "old_text": {"type": "string", "minLength": 1},
                                "new_text": {"type": "string"},
                            },
                            "required": ["old_text", "new_text"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["path"],
                "oneOf": [{"required": ["old_text", "new_text"]}, {"required": ["replacements"]}],
            },
            fn=edit_file,
            parallelism=PARALLEL_EXCLUSIVE,
        ),
        Tool(
            name="bash",
            description=bash_get_description(),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Command to execute"},
                    # 模型没有「这条命令要跑多久」的先验，给锚点比让它猜准：
                    # 实测它传过 1800/900/120，也有 2 次干脆没传（30s 被砍）。
                    "timeout": {
                        "type": "integer",
                        "description": (
                            "Timeout in seconds. Defaults to 300. "
                            "Pass a larger value for slow commands: "
                            "~120 for one test file, ~300-600 for a test directory, "
                            "1800 for a full suite, build, or dependency install. "
                            "On timeout the command is killed and you get "
                            "exit_code=-1 with a 'Command timed out' message."
                        ),
                    },
                },
                "required": ["command"],
            },
            fn=bash,
            parallelism=PARALLEL_EXCLUSIVE,
            # 与 bash() 的默认值一致：executor 的预算 = 这个数 + 15s 宽限，
            # 保证总是 bash 自己先响，模型拿到的是有输出的超时结果。
            timeout=BASH_DEFAULT_TIMEOUT,
        ),
        Tool(
            name="grep",
            description="Search file contents for a pattern. Returns matching lines. Relative paths resolve against the working directory.",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Search pattern (regex)"},
                    "path": {"type": "string", "description": "Directory or file to search (absolute or relative to working directory)"},
                    "glob": {"type": "string", "description": "File pattern e.g. '*.py'"},
                    "limit": {"type": "integer", "minimum": 1, "description": "Maximum matching lines across all files"},
                    "context": {"type": "integer", "minimum": 0, "description": "Lines of surrounding context"},
                    "literal": {"type": "boolean", "description": "Treat the search pattern as literal text"},
                    "ignore_case": {"type": "boolean"},
                },
                "required": ["pattern"],
            },
            fn=grep,
            parallelism=PARALLEL_SAFE,
        ),
        Tool(
            name="find",
            description="Find files by glob pattern. Returns matching file paths.",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Glob pattern e.g. '*.py'"},
                    "path": {"type": "string", "description": "Directory to search (absolute or relative to working directory)"},
                    "limit": {"type": "integer", "minimum": 1, "description": "Maximum matching files"},
                },
                "required": ["pattern"],
            },
            fn=find,
            parallelism=PARALLEL_SAFE,
        ),
        Tool(
            name="ls",
            description="List directory contents. Returns entries with '/' suffix for directories.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path (absolute or relative to working directory)"},
                    "limit": {"type": "integer", "minimum": 1, "description": "Maximum directory entries"},
                },
            },
            fn=ls,
            parallelism=PARALLEL_SAFE,
        ),
        Tool(
            name="search",
            description="Search the web for up-to-date information and return relevant results.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "max_results": {"type": "integer", "description": "Maximum number of results"},
                },
                "required": ["query"],
            },
            fn=search,
            parallelism=PARALLEL_CAUTION,
        ),
    ]


