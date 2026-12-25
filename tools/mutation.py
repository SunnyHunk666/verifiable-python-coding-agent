"""只读边界 —— 判断一次工具调用会不会改动用户的项目。

## 为什么需要单独一个模块

在普通对话（没有 active goal）里，模型仍然看得见 ``write`` / ``edit`` /
``bash``。原先没有任何东西阻止它直接改文件：验证闸门只在
``goal_complete`` 里有，而普通对话根本不会走到那个工具。于是「只是聊聊」
和「真的动手」之间没有边界，模型一句「我帮你改好了」就能把文件写掉，
既没有 outcome，也没有验证记录。

这个模块只回答一个问题：**这次调用会不会写东西？**
它不负责执行策略（那是 ToolExecutor 的事），也不负责提示
（那是 create_agent 的事）。

## 为什么 bash 用「默认拒绝」，而不是「只拦已知写命令」

``python foo.py``、``node build.js`` 这类命令从字符串上无法判断
它到底写不写盘。只拦 ``rm`` / ``>`` 会留下大量绕过路径 —— 一个
从未见过的脚本就是最典型的绕过方式。普通对话里跑未知脚本的收益
（算个数、看个输出）远小于它偷偷改掉项目文件的风险，所以这里
反过来：**只放行明确只读的命令**，其余一律拦下。要执行修改，
用户显式用 ``/goal`` 启动任务即可。

测试运行器（pytest / unittest / npm test …）是例外：它们会写缓存，
但不改源码，而且普通对话里「跑一下看看」是很正常的诉求。

## 与 VerifyLedger.note_mutation 的关系

两者判断的是不同问题，**故意不共用同一套宽严标准**：

- 账本问「这次调用之后还能不能算干净」，宁可多标脏（漏标会让
  闸门失效），所以「不在只读表里」就记为脏；
- 这里的守卫问「要不要直接拒绝用户没授权的写」，必须少误杀
  （误杀会让普通对话寸步难行），所以只拒绝**明确会写**的调用。

共用一套表会让其中一边必然错：严格表会把大量只读命令判脏，
宽松表会放行未知脚本。两处都写了注释指向这里，改的时候别只改一边。

## 边界：这是策略守卫，不是沙箱

它拦的是「模型顺手改了文件」这类普通误操作，不是对抗性逃逸。
`find -exec sh -c ...`、动态拼接的脚本仍可能绕过命令字符串检查。
真正的隔离要靠独立进程 / 容器 / 只读挂载 —— 这里只保证
**在单进程交互模式下，没有 active goal 就不给写入口**。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

# 工具名层面的写操作。apply_patch 目前不在内置工具里，但第三方工具
# 常按这个约定命名；留着不会误伤 —— 名字命中才拦。
MUTATING_TOOLS = frozenset({"write", "edit", "apply_patch", "git_commit", "scratch_check"})

# 普通对话里连「入口」都不该给模型看的工具。
# bash 仍然可见：只读命令（ls / git status / pytest）是普通对话的刚需，
# 由下面的命令级守卫兜底。
CHAT_HIDDEN_TOOLS = frozenset(MUTATING_TOOLS | {"goal_complete", "complete_task", "run_project"})

# ---------------------------------------------------------------------------
# bash 判断
# ---------------------------------------------------------------------------

# 明确只读的命令前缀。**必须放长前缀在前**（`git diff` 在 `git` 前、
# `python -m pytest` 在 `python` 前），匹配用的是 startswith。
_READ_ONLY_BASH_PREFIXES = (
    "cd", "ls", "cat", "pwd", "echo", "printf", "which", "type", "where",
    "find", "grep", "rg", "head", "tail", "wc", "tree", "file", "stat",
    "du", "df", "env", "printenv", "date", "uname", "whoami", "id",
    "git status", "git diff", "git log", "git show", "git branch",
    "git remote", "git rev-parse", "git ls-files", "git blame",
    "git --version", "git config --get", "git config --list",
    "python --version", "python -V", "python3 --version",
    "python -m pytest", "python -m unittest", "python -m compileall",
    "pytest", "py.test", "tox", "nox", "npm test", "npm run test",
    "npm run lint", "npm ls", "node --version", "npm --version",
    "go test", "go vet", "cargo test", "cargo check", "mvn test",
    "rspec", "phpunit", "dotnet test", "swift test",
)

# `cd foo && pytest` 很常见。cd 本身不改文件，剥掉后按剩余命令判断。
_CD_PREFIX = re.compile(
    r"^\s*cd\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s*(?:&&|;)\s*", re.IGNORECASE
)

# 明确写文件的命令。作为第二道保险：即使某个前缀表漏了，
# 命令里出现这些词也会被拦。
_MUTATING_BASH = re.compile(
    r"(?:^|[;&|]\s*)(?:rm|rmdir|mv|cp|tee|touch|mkdir|chmod|chown|ln|"
    r"truncate|dd|install)\b"
    r"|(?:^|[;&|]\s*)sed\s+(?:-[A-Za-z]*i\b|--in-place\b)"
    r"|(?:^|[;&|]\s*)perl\s+-[A-Za-z]*i\b"
    r"|(?:^|[;&|]\s*)git\s+(?:add|commit|checkout|reset|clean|apply|merge|"
    r"rebase|stash|push|tag|init|rm|mv|restore|switch|cherry-pick)\b"
    r"|(?:^|[;&|]\s*)(?:pip|pip3)\s+(?:install|uninstall)\b"
    r"|(?:^|[;&|]\s*)npm\s+(?:install|uninstall|ci|publish)\b"
    r"|(?:^|[;&|]\s*)(?:yarn|pnpm)\s+(?:add|remove|install)\b"
    # find 本身只读，但这两个 flag 会执行写操作。
    r"|\s-delete\b"
    r"|\s-exec(?:dir)?\s+(?:rm|mv|cp|sed|tee|chmod|chown)\b"
    r"|\bxargs\s+(?:rm|mv|cp|sed|tee|chmod|chown)\b",
    re.IGNORECASE,
)

# 内联解释器：`python -c "..."` / `node -e "..."`。
# 直接整条拒绝会把「算一下 2+2」也拦掉，所以看 payload 里有没有写操作。
_INLINE_EVAL = re.compile(r"^\s*(?:python[0-9.]*|py(?:\s+-3)?|node)\s+(?:-c|-e|--eval)\s+(.+)", re.IGNORECASE | re.DOTALL)

_INLINE_WRITE_HINTS = re.compile(
    r"open\s*\([^)]*['\"][^'\"]*[wax]\+?[^'\"]*['\"]"
    r"|write_text\s*\(|write_bytes\s*\("
    r"|os\.(?:remove|unlink|rename|replace|mkdir|makedirs)\s*\("
    r"|shutil\.(?:rmtree|move|copy|copyfile)\s*\("
    r"|fs\.(?:writeFile|unlink|rename|rm|mkdir)\w*\s*\("
    r"|subprocess\.(?:run|call|Popen)\s*\(",
    re.IGNORECASE,
)


def _split_segments(command: str) -> list[str]:
    """按 ``&&`` / ``||`` / ``;`` / ``|`` 切命令，但不动引号里的内容。

    不用 shlex：项目要跨 Windows/Linux，且这里只需要粗切，
    一个手写状态机比处理两套 shell 转义规则更可控。
    """
    segments: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        two = command[i:i + 2]
        if two in ("&&", "||"):
            segments.append("".join(buf))
            buf = []
            i += 2
            continue
        if ch in (";", "|"):
            segments.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    segments.append("".join(buf))
    return [s.strip() for s in segments if s.strip()]


def _has_file_redirect(command: str) -> bool:
    """只看**引号外**的 `>`。

    `python -c "print(1 > 2)"` 里的 `>` 是比较运算符，不是重定向；
    直接把整条命令里的 `>` 当写盘，会把无害的内联脚本也拦掉。
    """
    i = 0
    quote = ""
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == "\\" and i + 1 < len(command):
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == ">":
            j = i + 1
            if j < len(command) and command[j] == ">":
                j += 1
            while j < len(command) and command[j] in " \t":
                j += 1
            if j < len(command) and command[j] == "&":
                # fd 复制（2>&1），不是写文件
                i = j + 1
                continue
            start = j
            while j < len(command) and command[j] not in " \t;&|":
                j += 1
            target = command[start:j].strip("\"'")
            if target.lower() not in ("/dev/null", "nul"):
                return True
            i = j
            continue
        i += 1
    return False


def _is_read_only_segment(segment: str) -> bool:
    text = segment.strip()
    while True:
        m = _CD_PREFIX.match(text)
        if not m:
            break
        text = text[m.end():].strip()
    if not text:
        return True

    inline = _INLINE_EVAL.match(text)
    if inline:
        # 内联脚本只有「看起来没有写」才放行。这是近似判断：
        # 动态拼接出的写操作仍然可能绕过，但普通对话的威胁模型
        # 是「模型顺手改文件」，不是对抗性构造。
        return not bool(_INLINE_WRITE_HINTS.search(inline.group(1)))

    lowered = text.lower()
    return any(
        lowered == p or lowered.startswith(p + " ") or lowered.startswith(p + "\t")
        for p in _READ_ONLY_BASH_PREFIXES
    )


def bash_is_mutating(command: str) -> bool:
    """这条 bash 命令是否可能改动工作区。

    默认拒绝：只要有一段不是明确的只读命令，就算会写。
    """
    text = (command or "").strip()
    if not text:
        return False
    if _has_file_redirect(text):
        return True
    if _MUTATING_BASH.search(text):
        return True
    return not all(_is_read_only_segment(s) for s in _split_segments(text))


def is_mutating_tool_call(tool_name: str, arguments: dict[str, Any] | None = None) -> bool:
    """工具调用层面的统一判断。"""
    if tool_name in MUTATING_TOOLS:
        return True
    if tool_name == "bash":
        return bash_is_mutating(str((arguments or {}).get("command", "")))
    return False


def blocked_mutation_message(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> str | None:
    """会写 → 返回给模型的拒绝说明；只读 → None。

    说明里必须给出**下一步怎么做**，否则模型只会换个工具重试同一件事。
    """
    if not is_mutating_tool_call(tool_name, arguments):
        return None
    target = ""
    if tool_name == "bash":
        target = str((arguments or {}).get("command", "")).strip()
    else:
        target = str((arguments or {}).get("path", "")).strip()
    detail = f"\n目标: {target}" if target else ""
    return (
        "[只读模式] 当前是普通对话，没有 active goal，不能修改文件或执行写操作。"
        f"\n被拒绝的调用: {tool_name}{detail}\n"
        "如果这确实是一个要落地的任务，请让用户用 /goal <目标> 启动任务；"
        "如果只是讨论，请直接回答，不要尝试改动任何文件。"
    )


def visible_tools(tools: Iterable[Any], goal_active: bool) -> list[Any]:
    """普通对话里去掉写工具的入口；goal 模式下原样返回。"""
    items = list(tools)
    if goal_active:
        return items
    return [t for t in items if getattr(t, "name", "") not in CHAT_HIDDEN_TOOLS]
