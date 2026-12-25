"""短期对话记忆 — 消息持久化 + 自动上下文压缩。

职责：管理当前会话的消息列表，当 token 接近上限时自动压缩早期消息为摘要。
长期知识记忆由 memory/manager.py 独立管理。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.llm import call_llm

# ---------------------------------------------------------------------------
# 配置常量
# ---------------------------------------------------------------------------

# 上下文窗口。不同模型的真实窗口不同（64k / 128k / 256k），硬编码一个值
# 一定会在某个模型上判错 —— 用环境变量兜住，默认按 128k。
MAX_CONTEXT_LENGTH = int(os.environ.get("OPENCLAW_CONTEXT_LENGTH", "128000"))

COMPRESS_THRESHOLD = 0.9              # 在「可用预算」的 90% 处触发
RESERVED_OUTPUT_TOKENS = 8_000        # 给本次回复留的输出预算，不算进可用上下文
KEEP_MESSAGES_ON_COMPRESS = 4         # 压缩后保留最近 N 条消息
COMPRESS_RETRY_AFTER = 10_000         # 压缩失败后，上下文再涨这么多 token 才重试
MESSAGE_KEYS = {"role", "content", "tool_calls", "tool_call_id", "reasoning_content", "responses_output"}

# ---------------------------------------------------------------------------
# 结构化摘要
# ---------------------------------------------------------------------------
#
# 为什么不用自由文本：
#   一段 200 字摘要压缩两三次之后，最先丢的恰好是 agent 最需要的东西 ——
#   改过哪些文件、当前卡在什么错上、下一步该做什么。自由文本没有字段，
#   丢失是静默的；结构化之后，缺哪一段是可以被检测和继承的。
#
# 存储格式故意用「固定二级标题 + 一段正文」而不是 JSON：
#   ① 模型更容易稳定遵守（JSON 的引号/转义经常出错）
#   ② 作为 system 消息注入时更省 token（不必重复 key 名）
#   ③ 人能直接读，出问题时不用先反序列化

_SUMMARY_PREFIX = "对话历史摘要："

# 字段 → 标题。顺序即渲染顺序。
_SECTION_LABELS: dict[str, str] = {
    "goal": "目标",
    "constraints": "用户约束",
    "done": "已完成",
    "decisions": "关键决策",
    "open_issues": "未解决问题",
    "errors": "关键报错",
    "next_steps": "下一步",
}
_LABEL_TO_FIELD = {label: key for key, label in _SECTION_LABELS.items()}

_FILES_LABEL = "改动文件"
_NOTES_LABEL = "备注"

# 路径与说明的分隔符。刻意不用 ":" —— Windows 路径自带盘符冒号，
# 用 ":" 解析 `C:\repo\a.py: 修了 X` 会在盘符处截断。
_FILE_NOTE_SEP = " — "

_HEADER_RE = re.compile(r"^##\s*(.+?)\s*$", re.MULTILINE)
# LLM 用这些写法表示「这一段没有内容」。出现时必须**清空**旧值，
# 而不是当成缺失去继承 —— 否则已解决的问题会永远挂在摘要里。
_EMPTY_MARKERS = {"（无）", "(无)", "无", "无内容", "-"}

# 这些工具的调用会改文件；用于**确定性**地抽取「改动文件」，
# 不依赖 LLM 记忆（它会漏、会编）。
_MUTATING_TOOLS = {"write", "edit"}
# 只认 shell 重定向。排除 `2>&1`、`a >= b`、`->` 这类误命中。
_REDIRECT_RE = re.compile(r"(?<![0-9&<>=])>{1,2}\s*([^\s;&|]+)")

MAX_SUMMARY_FILES = 30

# `- path:42 — 说明` 里的行号。贪婪匹配路径部分，所以 Windows 的
# `C:\repo\a.py:42` 会拆成 (`C:\repo\a.py`, 42)，不会在盘符处截断。
_PATH_LINE_RE = re.compile(r"^(.*):(\d+)$")

# 文件被改动、但模型这轮没给新描述时，在旧描述后追加的「陈旧标记」。
# 计数是累计的：连续几轮没描述，N 会一直涨。
_STALE_RE = re.compile(r"（此后又有 (\d+) 次改动）$")

# 兜底说明由这些片段组成，例如「写入 1 次、修改 2 次」。
_FALLBACK_PART_RE = re.compile(r"(写入|修改|shell 重定向) (\d+) 次")
_KIND_LABELS: list[tuple[str, str]] = [
    ("write", "写入"),
    ("edit", "修改"),
    ("redirect", "shell 重定向"),
]
_LABEL_TO_KIND = {label: kind for kind, label in _KIND_LABELS}

# 工具失败时 executor 返回 `Error: ...`。失败的调用不算「改过这个文件」。
_FAILED_RESULT_PREFIX = "Error:"


@dataclass(frozen=True)
class FileEvent:
    """一次确定性的文件改动。line 只有 edit 才有（结果里的首个改动行）。"""

    path: str
    kind: str                 # write / edit / redirect
    line: int | None = None


@dataclass
class StructuredSummary:
    """压缩摘要的结构化表示。所有字段都是自由文本，只有 files 是列表。"""

    goal: str = ""
    constraints: str = ""
    done: str = ""
    decisions: str = ""
    open_issues: str = ""
    errors: str = ""
    next_steps: str = ""
    files: list[str] = field(default_factory=list)
    # 路径 → 一句话说明。键必须是 files 里的元素，否则不渲染。
    file_notes: dict[str, str] = field(default_factory=dict)
    # 路径 → 最近一次 edit 的首个改动行号。整文件 write 会让旧行号作废。
    file_lines: dict[str, int] = field(default_factory=dict)
    notes: str = ""

    def render(self) -> str:
        """渲染成注入上下文的文本。空字段省略，避免每轮白付 token。"""
        lines = [_SUMMARY_PREFIX]
        for key, label in _SECTION_LABELS.items():
            value = (getattr(self, key) or "").strip()
            if value:
                lines.append(f"## {label}\n{value}")
        if self.files:
            lines.append(f"## {_FILES_LABEL}")
            for path in self.files:
                note = (self.file_notes.get(path) or "").strip()
                line = self.file_lines.get(path)
                location = f"{path}:{line}" if line else path
                lines.append(
                    f"- {location}{_FILE_NOTE_SEP}{note}"
                    if note else f"- {location}"
                )
        if self.notes.strip():
            lines.append(f"## {_NOTES_LABEL}\n{self.notes.strip()}")
        return "\n".join(lines)

    def merged_with(self, sections: dict[str, str]) -> "StructuredSummary":
        """把 LLM 本轮产出的段落合并进来。

        合并规则（这是结构化摘要的核心收益）：
          - 本轮**没给**的段落 → 继承旧值，信息不会因为一次遗漏就蒸发
          - 本轮给了「（无）」→ 清空，表示这件事已经不存在了
        """
        merged = StructuredSummary(
            **{key: getattr(self, key) for key in _SECTION_LABELS},
            files=list(self.files),
            file_notes=dict(self.file_notes),
            file_lines=dict(self.file_lines),
            notes=self.notes,
        )
        for key, raw in sections.items():
            if key not in _SECTION_LABELS:
                continue
            value = (raw or "").strip()
            setattr(merged, key, "" if _is_empty_marker(value) else value)
        return merged


def _is_empty_marker(value: str) -> bool:
    return (value or "").strip() in _EMPTY_MARKERS


def _parse_file_lines(content: str) -> list[tuple[str, str]]:
    """解析「改动文件」段落：`- 路径 — 说明`。

    兼容旧格式 `- 路径`（没有说明）。分隔符用 " — " 而不是 ":"，
    因为 Windows 路径自带盘符冒号。
    """
    entries: list[tuple[str, str]] = []
    for line in (content or "").splitlines():
        line = line.strip()
        if not line.startswith("- "):
            continue
        body = line[2:].strip()
        if not body:
            continue
        if _FILE_NOTE_SEP in body:
            path, note = body.split(_FILE_NOTE_SEP, 1)
        else:
            path, note = body, ""
        path = path.strip()
        if path:
            entries.append((path, note.strip()))
    return entries


def _split_path_line(location: str) -> tuple[str, int | None]:
    """把 `path:42` 拆成 (`path`, 42)；没有行号的原样返回。

    只认「末尾全是数字」的冒号，所以 `C:\\repo\\a.py` 不会被当成行号。
    """
    location = (location or "").strip()
    match = _PATH_LINE_RE.match(location)
    if match:
        return match.group(1).strip(), int(match.group(2))
    return location, None


def _strip_stale_marker(note: str) -> tuple[str, int]:
    """拆出描述正文和已有的陈旧计数：`修复 X（此后又有 2 次改动）`。"""
    note = (note or "").strip()
    match = _STALE_RE.search(note)
    if match is None:
        return note, 0
    return note[:match.start()].rstrip(), int(match.group(1))


def _mark_stale(note: str, added: int) -> str:
    """在旧描述后累加「此后又有 N 次改动」。

    为什么需要它：模型只在它认为重要时更新描述。文件这轮又改了、模型却
    没给新说明时，旧说明会继续被当成现状 —— 这比没有说明更危险。
    标记不改写描述（系统不知道改了什么），只标注「它已经旧了」。
    """
    base, previous = _strip_stale_marker(note)
    return f"{base}（此后又有 {previous + added} 次改动）"


def _parse_fallback_counts(note: str) -> dict[str, int]:
    """解析兜底说明里的动作次数，例如「写入 1 次、修改 2 次」。"""
    counts: dict[str, int] = {}
    for label, number in _FALLBACK_PART_RE.findall(note or ""):
        kind = _LABEL_TO_KIND.get(label)
        if kind:
            counts[kind] = counts.get(kind, 0) + int(number)
    return counts


def _is_fallback_note(note: str) -> bool:
    """整条说明是否只由「动作 + 次数」组成（没有模型写的描述）。"""
    note = (note or "").strip()
    if not _parse_fallback_counts(note):
        return False
    remainder = _FALLBACK_PART_RE.sub("", note).replace("、", "").strip()
    return not remainder


def _format_counts(counts: dict[str, int]) -> str:
    parts = [
        f"{label} {counts[kind]} 次"
        for kind, label in _KIND_LABELS
        if counts.get(kind)
    ]
    return "、".join(parts)


def _first_changed_line(content: str | None) -> int | None:
    """从 edit 的工具结果里取 `first_changed_line`（JSON 序列化后的 dict）。"""
    if not content:
        return None
    try:
        data = json.loads(content)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    line = data.get("first_changed_line")
    if isinstance(line, bool) or not isinstance(line, int) or line <= 0:
        return None
    return line


def parse_summary(text: str) -> StructuredSummary:
    """把渲染后的摘要文本解析回结构体。

    容错优先：解析不出任何标题时，整段进 `notes`（旧版自由文本摘要、
    或模型没按格式输出）。**不能因为格式不对就丢掉摘要** —— 那等于
    把上下文直接清零。
    """
    body = text or ""
    if _SUMMARY_PREFIX in body:
        body = body.split(_SUMMARY_PREFIX, 1)[1]

    headers = list(_HEADER_RE.finditer(body))
    if not headers:
        return StructuredSummary(notes=body.strip())

    result = StructuredSummary()
    for i, match in enumerate(headers):
        label = match.group(1).strip()
        end = headers[i + 1].start() if i + 1 < len(headers) else len(body)
        content = body[match.end():end].strip()

        if label == _FILES_LABEL:
            result.files = []
            result.file_notes = {}
            result.file_lines = {}
            for location, note in _parse_file_lines(content):
                path, line = _split_path_line(location)
                if not path:
                    continue
                result.files.append(path)
                if note:
                    result.file_notes[path] = note
                if line is not None:
                    result.file_lines[path] = line
        elif label == _NOTES_LABEL:
            result.notes = content
        elif label in _LABEL_TO_FIELD:
            key = _LABEL_TO_FIELD[label]
            setattr(result, key, "" if _is_empty_marker(content) else content)
        # 未知标题忽略：模型偶尔会自造段落，不值得为它破坏解析
    return result


def _parse_sections(text: str) -> dict[str, str]:
    """解析 LLM 本轮产出的段落，只保留约定的 7 个字段。

    与 `parse_summary` 的区别：那个用于读回**我们自己渲染的**完整摘要
    （含改动文件/备注），这个只用于读模型的输出。模型自造标题一律忽略。
    """
    headers = list(_HEADER_RE.finditer(text or ""))
    sections: dict[str, str] = {}
    for i, match in enumerate(headers):
        label = match.group(1).strip()
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        content = text[match.end():end].strip()
        if label == _FILES_LABEL:
            # 「改动文件」原样带出，由 compress 校验路径后再合并；
            # 这里不做解析，避免把模型编的路径当成事实。
            sections["_files_raw"] = content
            continue
        key = _LABEL_TO_FIELD.get(label)
        if key is None:
            continue
        sections[key] = content
    return sections


def _extract_file_events(messages: list[dict[str, Any]]) -> list[FileEvent]:
    """从工具调用（及其结果）里确定性抽取「哪个文件被怎么动了」。

    返回 FileEvent 列表，kind ∈ {"write", "edit", "redirect"}。
    - edit 会从配对的 tool 结果里取 `first_changed_line`，给摘要一个行锚点；
    - 结果是 `Error: ...` 的调用不算改动 —— 失败时路径参数照样出现在消息里，
      不排除就会在摘要里留下「没改成功却列着」的文件。

    比起让 LLM 回忆「我改过哪些文件、改了什么」，这条路径不会漏、不会编，
    而且免费。LLM 只负责补「改了什么」的描述，路径集合由这里决定。
    """
    # tool 结果按 tool_call_id 配对。一次 assistant 可以发多个调用，
    # 结果消息可能分散在后面的若干条里，所以先整体建索引再遍历。
    results: dict[str, str] = {}
    for message in messages:
        if message.get("role") != "tool":
            continue
        call_id = message.get("tool_call_id")
        if call_id:
            results[call_id] = str(message.get("content") or "")

    events: list[FileEvent] = []
    for message in messages:
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            name = function.get("name")
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except (ValueError, TypeError):
                    arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}

            if name in _MUTATING_TOOLS:
                path = arguments.get("path")
                if not path:
                    continue
                result = results.get(call.get("id"))
                if result and result.lstrip().startswith(_FAILED_RESULT_PREFIX):
                    continue
                line = _first_changed_line(result) if name == "edit" else None
                events.append(FileEvent(str(path), name, line))
            elif name == "bash":
                command = str(arguments.get("command") or "")
                for target in _REDIRECT_RE.findall(command):
                    target = target.strip().strip("\"'")
                    if not target or target.startswith(("&", "=")):
                        continue
                    if target in ("/dev/null", "1", "2"):
                        continue
                    events.append(FileEvent(target, "redirect"))
    return events


def _extract_files_from_messages(messages: list[dict[str, Any]]) -> list[str]:
    """只要路径列表（去重、保持顺序）。"""
    return _merge_files([event.path for event in _extract_file_events(messages)])


def _match_known_path(candidate: str, known: list[str]) -> str | None:
    """把模型给的路径对齐到已知路径；对不上就返回 None（丢弃）。

    只做分隔符和 `./` 前缀的归一化，不做模糊匹配 —— 宁可少一条描述，
    也不能让一个不存在的路径进入摘要。
    """
    def normalize(path: str) -> str:
        path = str(path).strip().replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        return path

    target = normalize(candidate)
    for path in known:
        if normalize(path) == target:
            return path
    return None


def _merge_files(*groups: list[str], cap: int = MAX_SUMMARY_FILES) -> list[str]:
    """合并文件列表：去重、保持出现顺序、只保留最近 cap 个。"""
    seen: set[str] = set()
    ordered: list[str] = []
    for group in groups:
        for path in group:
            path = str(path).strip().strip("\"'")
            if not path or path in seen:
                continue
            seen.add(path)
            ordered.append(path)
    return ordered[-cap:]

# ---------------------------------------------------------------------------
# ConversationMemory
# ---------------------------------------------------------------------------


class ConversationMemory:
    """短期对话记忆 — 负责会话内消息管理和自动压缩。

    功能：
    - 消息自动持久化到 session.jsonl
    - 崩溃恢复：重启时从 jsonl 恢复，清理未完成的 tool 调用链
    - Token 超阈值时自动调用 LLM 压缩早期消息为摘要
    - 摘要注入到后续对话上下文中
    - 压缩时可触发回调（用于提取长期记忆）

    不负责长期记忆（由 memory/manager.py 处理）。
    """

    def __init__(
        self,
        project_root: Path | str | None = None,
        on_compress: "Any | None" = None,
    ) -> None:
        if project_root is None:
            project_root = Path.cwd()
        root = Path(project_root)
        self._session_dir = root / "memory" / "short_term"
        self._session_file = self._session_dir / "session.jsonl"
        self._session_dir.mkdir(parents=True, exist_ok=True)

        self.messages: list[dict[str, Any]] = []
        self._summary: str | None = None       # 压缩产生摘要的渲染文本（向后兼容）
        self._structured: StructuredSummary | None = None  # 摘要的结构化表示
        self._on_compress: "Any | None" = on_compress  # 压缩回调
        # 最近一次 LLM 回报的真实上下文大小（prompt + completion）。
        # 注意：带 tool_calls 的 assistant 消息**也有** usage，必须一起记 ——
        # 之前只在「无 tool_calls 的最终回复」上记，导致 ReAct 循环里永远
        # 拿不到信号、压缩一次都不触发。
        self._last_total_tokens: int = 0
        # 上次压缩失败时的上下文大小；-1 表示没有失败。用于避免每回合重试。
        self._compress_failed_at: int = -1

        self._load_and_recover()

    # ===================================================================
    # 持久化 & 恢复
    # ===================================================================

    def _load_and_recover(self) -> None:
        """从 session.jsonl 恢复消息，清理崩溃导致的未完成 tool 调用链。"""
        if not self._session_file.exists():
            return

        for line in self._session_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
                self.messages.append(msg)
            except json.JSONDecodeError:
                pass

        # ---- 恢复摘要 ----
        # 摘要消息格式：{"role": "system", "content": "对话历史摘要：\n..."}
        for i, msg in enumerate(self.messages):
            if msg.get("role") == "system" and "对话历史摘要" in str(msg.get("content", "")):
                self._summary = msg["content"]
                self._structured = parse_summary(self._summary)
                break

        # ---- 崩溃恢复：清理未完成的 tool 调用链 ----
        need_rewrite = False
        for index in range(len(self.messages) - 1, -1, -1):
            message = self.messages[index]
            if message.get("role") != "assistant" or not message.get("tool_calls"):
                continue

            tail = self.messages[index + 1:]
            if tail and not all(item.get("role") == "tool" for item in tail):
                break

            # 找到未完成的 tool 调用链，从它的 user 消息开始截断
            start = index - 1 if index > 0 and self.messages[index - 1].get("role") == "user" else index
            del self.messages[start:]
            need_rewrite = True
            break

        if need_rewrite:
            self._rewrite_session()

        # 恢复出来的历史没有 usage 可用，先用估算值兜底 —— 否则续跑一个
        # 已经很长的会话时，第一回合会误以为上下文是空的。
        if self.messages:
            self._last_total_tokens = self.estimate_tokens()

    def _rewrite_session(self) -> None:
        """全量重写 session.jsonl。"""
        with self._session_file.open("w", encoding="utf-8") as f:
            for message in self.messages:
                f.write(json.dumps(message, ensure_ascii=False) + "\n")

    def reset(self) -> None:
        """清空全部消息与摘要，并重写 session.jsonl（会话收尾时调用）。

        长期记忆（memory/topics、history）不在此清理——那是 MemoryManager 的职责。
        """
        self.messages = []
        self._summary = None
        self._structured = None
        self._last_total_tokens = 0
        self._compress_failed_at = -1
        self._rewrite_session()

    # ===================================================================
    # 消息管理
    # ===================================================================

    def truncate(self, keep: int) -> None:
        """截断到前 keep 条消息，并重写 session.jsonl（断点恢复用）。

        为什么恢复时要截断而不是留着：
            快照之后追加的消息来自**崩溃的那一轮**，可能是半成品
            （LLM 回了但工具没跑完、工具跑了但没回填）。保留它们会让
            agent 看到一段自相矛盾的历史，比重跑那一轮更糟。

        什么时候不该截断：
            每次 flow.run() 开头都会 add_message(goal_message) —— 这条是
            恢复后新加的，不在快照的计数里，所以 truncate 要在这条之前调用
            （见 AgentRuntime.enable_checkpoint 的调用时序）。
        """
        if keep < 0:
            keep = 0
        if len(self.messages) <= keep:
            return
        removed = len(self.messages) - keep
        self.messages = self.messages[:keep]
        self._rewrite_session()
        print(f"[Checkpoint] 历史截断：丢弃崩溃轮次的 {removed} 条消息")

    def add_message(self, message: dict[str, Any]) -> None:
        """添加一条消息，持久化到 jsonl，并记录最近一次真实上下文大小。

        **这里不触发压缩**。压缩改由 `maybe_compress()` 在「新回合开始前」
        调用，原因见那个方法的 docstring：ToolCallNode 是一条工具结果一次
        add_message，在这里压缩可能切在 assistant(tool_calls) 与它的 tool
        结果之间，把合法的调用链拆到摘要边界两边。
        """
        usage = message.get("usage") or {}
        total_tokens = usage.get("total_tokens") or (
            (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
        )
        if total_tokens:
            self._last_total_tokens = int(total_tokens)

        # 只保留合法 key
        clean = {key: value for key, value in message.items() if key in MESSAGE_KEYS}
        self.messages.append(clean)

        # 持久化
        with self._session_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(clean, ensure_ascii=False) + "\n")

    def build_context(self, system_prompt: str = "") -> list[dict[str, Any]]:
        """组装传给 LLM 的完整消息列表。

        格式：[system(system_prompt)] + messages。
        摘要已在 compress 时作为 messages[0] 的一条独立 system 消息存储，
        这里不再拼进 system prompt —— system prompt 保持完全静态，
        prompt cache 前缀永远命中（摘要作为独立消息，低频变化）。
        """
        return [{"role": "system", "content": system_prompt}, *list(self.messages)]

    # ===================================================================
    # 上下文压缩
    # ===================================================================

    def compress(self, force: bool = False, run_callback: bool = True) -> str:
        """手动压缩上下文，将早期消息压缩为摘要。

        自动压缩仅在 token 超阈值时触发。此方法允许用户随时主动压缩。

        Args:
            force: 为 True 时跳过阈值和消息数检查，强制执行压缩
            run_callback: 压缩后是否触发 _on_compress 回调（退出收尾时传 False，
                由调用方自行负责归档，避免与「退出归档」重复）

        Returns:
            压缩结果说明（成功时返回摘要预览，跳过时返回原因）
        """
        if not force:
            return "手动压缩需要 force=True。自动压缩由系统在 token 超阈值时触发。"

        if len(self.messages) <= KEEP_MESSAGES_ON_COMPRESS:
            return f"消息只有 {len(self.messages)} 条，无需压缩（最少 {KEEP_MESSAGES_ON_COMPRESS + 1} 条）。"

        split_index = self._split_index()

        old_messages = self.messages[:split_index]
        recent_messages = self.messages[split_index:]

        if not old_messages:
            return "切割后无可压缩消息。"

        # ---- 调用 LLM 生成结构化摘要 ----
        # 摘要失败不能拖垮主循环：压缩是「优化」，不是「正确性前提」。
        # 返回错误串让调用方降级处理，绝不向上抛异常。
        existing = self._structured or StructuredSummary()
        # 上一次的摘要消息本身就在 old_messages 里；下面又作为「已有摘要」
        # 显式给出，不去重的话同一段摘要会付两遍 token。
        history_for_llm = [
            message for message in old_messages
            if not (
                message.get("role") == "system"
                and _SUMMARY_PREFIX in str(message.get("content", ""))
            )
        ]
        contract = "\n".join(f"## {label}" for label in _SECTION_LABELS.values())
        contract += f"\n## {_FILES_LABEL}"
        try:
            response = call_llm(
                messages=[
                    *history_for_llm,
                    {
                        "role": "user",
                        "content": (
                            "你在做上下文压缩。把上面的对话历史合并进「已有摘要」。\n"
                            "只输出下面这些二级标题，每个标题下写一段中文（≤120 字）；"
                            "没有内容的段落写（无）。不要输出其它标题、不要前言后语。\n"
                            f"{contract}\n"
                            f"{_FILES_LABEL}的格式：每条一行「- 路径 — 一句话说明改了什么」，"
                            "只写确实改动或创建过的文件，路径原样使用历史里出现过的写法"
                            "（不要写行号）；没有就写（无）。"
                            "本轮又改动过的文件，如果原说明已经不准确，必须重写这句说明。\n\n"
                            f"已有摘要：\n{existing.render()}"
                        ),
                    },
                ],
                tier="utility",
            )
        except Exception as exc:  # noqa: BLE001
            return f"压缩失败：{type(exc).__name__}: {exc}"

        raw = (response.get("content") or "").strip()
        if not raw:
            return "压缩失败：LLM 未返回摘要。"

        sections = _parse_sections(raw)
        files_raw = sections.pop("_files_raw", "")
        if sections or files_raw:
            merged = existing.merged_with(sections)
        else:
            # 模型没按格式输出。整段塞进备注，**保留旧的全部字段** ——
            # 格式不合规的代价不该是「上下文被清零」。
            merged = existing
            merged.notes = (
                f"{existing.notes}\n{raw}".strip() if existing.notes else raw
            )

        # ---- 改动文件：路径由系统决定，描述由模型补 ----
        # 路径来自 write/edit/bash 的调用参数，不会漏、不会编；模型只负责
        # 给每个已知路径写一句「改了什么」，且它的路径必须先通过白名单校验。
        events = _extract_file_events(old_messages)
        merged.files = _merge_files(
            existing.files, [event.path for event in events]
        )

        # 行锚点：edit 带结果里的首个改动行；整文件 write 会让旧行号作废。
        merged.file_lines = dict(existing.file_lines)
        for event in events:
            if event.line is not None:
                merged.file_lines[event.path] = event.line
            elif event.kind == "write":
                merged.file_lines.pop(event.path, None)

        # 模型这轮给出的描述。先剥掉陈旧标记 —— 它可能把上一轮的标记
        # 原样抄回来，那样「已有新描述」就永远清不掉标记了。
        described: dict[str, str] = {}
        for model_path, description in _parse_file_lines(files_raw):
            # 模型可能照抄渲染出来的 `path:42`，路径校验前先剥掉行号
            model_path, _ = _split_path_line(model_path)
            canonical = _match_known_path(model_path, merged.files)
            description, _ = _strip_stale_marker(description)
            if canonical and description:
                described[canonical] = description

        # 本轮每个路径按动作各动了几次。
        round_counts: dict[str, dict[str, int]] = {}
        for event in events:
            bucket = round_counts.setdefault(event.path, {})
            bucket[event.kind] = bucket.get(event.kind, 0) + 1

        notes = dict(existing.file_notes)
        for path in merged.files:
            if path in described:
                notes[path] = described[path]        # 新描述 → 标记自然消失
                continue
            counts = round_counts.get(path)
            if not counts:
                continue                             # 本轮没动 → 继承原说明
            old = notes.get(path, "")
            if old and not _is_fallback_note(old):
                # 有模型写的描述但本轮没更新 → 标注它已经陈旧，但不改写
                notes[path] = _mark_stale(old, sum(counts.values()))
            else:
                # 没有描述，或原说明本来就只是计数 → 累加计数兜底
                accumulated = _parse_fallback_counts(old)
                for kind, number in counts.items():
                    accumulated[kind] = accumulated.get(kind, 0) + number
                notes[path] = _format_counts(accumulated)

        # 被 cap 截掉的路径，其说明 / 行号也一并清掉，渲染时不会出现孤儿。
        merged.file_notes = {
            path: note for path, note in notes.items() if path in merged.files
        }
        merged.file_lines = {
            path: line
            for path, line in merged.file_lines.items()
            if path in merged.files
        }

        self._structured = merged
        self._summary = merged.render()

        # ---- 替换消息列表 ----
        summary_msg = {
            "role": "system",
            "content": self._summary,
        }
        self.messages = [summary_msg, *recent_messages]
        self._rewrite_session()

        # ---- 触发压缩回调 ----
        if run_callback and self._on_compress is not None:
            try:
                self._on_compress(self, old_messages)
            except Exception:
                pass

        preview = " / ".join(
            f"{label}:{getattr(merged, key)[:20]}"
            for key, label in _SECTION_LABELS.items()
            if getattr(merged, key)
        )
        return (
            f"已压缩 {len(old_messages)} 条消息为摘要，保留最近 {len(recent_messages)} 条。"
            f"字段：{preview or '仅备注'}；改动文件 {len(merged.files)} 个。"
        )

    def finalize(self) -> str:
        """会话收尾：把早期消息压缩为摘要并归档，只保留最近 KEEP 条。

        与 compress(force=True) 的区别：
          - compress 依赖「token 超阈值」触发，消息太少时直接跳过；
          - finalize 在退出时无条件调用 —— 消息充足则走完整压缩（摘要 + 回调归档
            旧原文 + 保留最近 KEEP 条），消息太少则原样保留全部，作为下次启动上下文。

        这样下一次启动时 session.jsonl 只有「摘要 + 少量最近消息」，
        不再整锅读回上一会话的全部原文（修复旧消息无限累积的螺�able）。
        """
        if not self.messages:
            return "无消息，跳过收尾压缩。"
        if len(self.messages) <= KEEP_MESSAGES_ON_COMPRESS:
            return (
                f"会话仅 {len(self.messages)} 条消息（≤{KEEP_MESSAGES_ON_COMPRESS}），"
                "全部保留为下次启动上下文。"
            )
        return self.compress(force=True, run_callback=False)

    # ===================================================================
    # 自动压缩（回合开始时触发）
    # ===================================================================

    def _split_index(self, keep: int = KEEP_MESSAGES_ON_COMPRESS) -> int:
        """计算可安全切割的位置：绝不把 assistant(tool_calls) 与它的 tool 结果拆开。

        切割点落在 tool 消息上时向前退到发起调用的 assistant。不退的话，
        被压缩掉的那段历史会以一条「没有对应 assistant 的 tool 消息」结尾，
        再发给摘要模型时是非法消息序列。
        """
        split = max(0, len(self.messages) - max(1, keep))
        while split > 0 and self.messages[split].get("role") == "tool":
            split -= 1
        # 停在这里就是安全的：切割点落在 assistant(tool_calls) 上时，它和
        # 后面的全部 tool 结果都留在 recent，old 以更早的消息结尾。
        # 不要再多退一步「把 user 也留给 recent」—— 当 recent 恰好是一整个
        # 长工具批次时，多退一步会把 split 推到 0，压缩直接失效，而这一段
        # 正是撑爆上下文的元凶。
        return split

    def estimate_tokens(self, system_prompt: str = "") -> int:
        """粗略估算上下文 token 数。

        只在两种情况下用：① provider 没回 usage；② 上一轮之后又追加了
        工具结果，真实 usage 已经过时。中文字符按 1.5 字/token，其余按
        4 字符/token —— 偏保守（宁早压，不晚压）。
        """
        total = 0.0
        texts: list[str] = [system_prompt] if system_prompt else []
        for message in self.messages:
            content = message.get("content")
            if content:
                texts.append(str(content))
            tool_calls = message.get("tool_calls")
            if tool_calls:
                texts.append(json.dumps(tool_calls, ensure_ascii=False))
        for text in texts:
            cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
            total += cjk / 1.5 + (len(text) - cjk) / 4.0
        return int(total)

    def maybe_compress(self, system_prompt: str = "") -> int:
        """在新回合开始前调用：上下文接近上限时压缩早期消息。

        为什么必须在这里、而不是 add_message 里：
            ToolCallNode 是「每跑完一个工具就 add_message 一次」。压缩如果
            发生在两条工具结果之间，消息列表不是完整的 —— 即使 _split_index
            保证了不拆调用链，被追加在压缩之后的 tool 结果也会接到一个已经
            换过的 messages 列表上，语义错乱。回合开始时是唯一稳定点：
            上一批工具结果全部到齐，下一批还没开始。

        为什么带 tool_calls 的消息也要计入：
            这类消息同样带 usage，而且**每一步都会出现**。旧实现用
            `not message.get("tool_calls")` 把它们排除掉，等于在 ReAct
            循环里永远不检查上下文 —— 长任务必然撞满窗口。

        Returns:
            本回合开始时的上下文估计 token 数（0 表示无法估计）。
        """
        limit = MAX_CONTEXT_LENGTH - RESERVED_OUTPUT_TOKENS
        trigger = limit * COMPRESS_THRESHOLD

        # 真实 usage 是上一轮的值，之后可能又追加了工具结果；估算值能
        # 覆盖这段增量。取两者较大值，宁可早压。
        estimated = self.estimate_tokens(system_prompt)
        total = max(self._last_total_tokens, estimated)

        if total <= trigger:
            return total

        # 上一次压缩失败过 → 等上下文再涨一段再试，避免每回合都撞同一个
        # 错误（比如 utility 模型不可用时，每个工具回合都白烧一次调用）。
        if (
            self._compress_failed_at >= 0
            and total < self._compress_failed_at + COMPRESS_RETRY_AFTER
        ):
            return total

        if len(self.messages) <= KEEP_MESSAGES_ON_COMPRESS:
            return total

        result = self.compress(force=True)
        if result.startswith("已压缩"):
            self._compress_failed_at = -1
            # 压缩后真实大小未知，用估算值重置，等下一次 usage 校准。
            self._last_total_tokens = self.estimate_tokens(system_prompt)
            print(
                f"[Context] {total} tokens 超过触发线 {int(trigger)}，{result}"
            )
        else:
            self._compress_failed_at = total
            print(f"[Context] 压缩未生效（{result}），本回合继续。")
        return total


# ---------------------------------------------------------------------------
# 向后兼容导出
# ---------------------------------------------------------------------------

# 保留旧名称别名，下游代码无需改动
Memory = ConversationMemory
