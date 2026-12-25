"""语言适配器 — 语法检查与验证命令建议。

设计目标：把「检查这个文件写得对不对」从 Python 专用逻辑抽象成可扩展接口，
让 write/edit 在落盘前能拦住最低级的错误（写坏的文件）。

三个职责：
    check_syntax(path, content)  落盘前校验，返回错误消息或 None
    detect(root)                 看 manifest 判断项目是什么技术栈
    suggest_verify(paths)        建议该跑什么验证命令（回灌给 agent）

--------------------------------------------------------------
为什么语法检查值得放在每次写入路径上
--------------------------------------------------------------
它不是「代码对不对」的判据，只是「成不成句」。但：

  - 成本极低（Python 是进程内 ast.parse，微秒级）
  - 拦住的是最蠢的错误（括号没配、缩进乱、引号漏）
  - 不拦的话 agent 要等下一步 read 回来才发现，白烧 2-3 步

即「把最便宜的检查放在最频繁的路径上」。它保证不了正确性 ——
`def add(a,b): return a-b` 语法完美但逻辑全错，那是测试的活。

--------------------------------------------------------------
成本分级：不同语言的检查代价差几个数量级
--------------------------------------------------------------
    Python / JSON / TOML   →  进程内，微秒     每次写入都查
    YAML                   →  进程内，毫秒     每次写入都查（若装了 PyYAML）
    JS / TS / Go           →  起进程，几十~几百 ms
    Rust / C / C++         →  起进程，秒级     不放写入路径

本模块**只做进程内的**。起进程的重检查留给「改完一批再跑」的阶段
（见 VERIFY_HINTS），避免每次写入都付进程启动成本。

--------------------------------------------------------------
为什么不用正则自己判语法
--------------------------------------------------------------
一定会错。括号配对、字符串转义、行连接符……正则表达不了。
各语言都有官方解析器，直接用；没有可靠进程内解析器的语言
（JS/TS/HTML/Vue 等）**保守跳过**，交给后续的 lint/构建兜底。
"""
from __future__ import annotations

import ast
import json
import tomllib
from pathlib import Path

# ---------------------------------------------------------------------------
# 检查结果
# ---------------------------------------------------------------------------


class SyntaxCheck:
    """语法检查结果。

    只做「通过 / 不通过」二值表达 —— 不返回「警告」这种中间态。
    理由：写入路径上的判断必须干脆，含糊的警告会污染 agent 的决策。
    """

    def __init__(self, ok: bool, message: str = ""):
        self.ok = ok
        self.message = message

    def __bool__(self) -> bool:
        return self.ok

    def __repr__(self) -> str:
        return f"SyntaxCheck(ok={self.ok}, message={self.message!r})"


OK = SyntaxCheck(True)


def _fail(msg: str) -> SyntaxCheck:
    return SyntaxCheck(False, msg)


# ---------------------------------------------------------------------------
# 进程内语法检查器
# ---------------------------------------------------------------------------

def _check_python(content: str) -> SyntaxCheck:
    """用标准库 ast.parse —— 编译流程的前三步（词法 → 语法 → AST）。

    SyntaxError 自带 lineno/offset，能给出精确位置，比「文件写坏了」
    对 agent 有用得多。
    """
    try:
        ast.parse(content)
        return OK
    except SyntaxError as e:
        loc = f"行 {e.lineno}" + (f", 列 {e.offset}" if e.offset else "")
        return _fail(f"{e.msg} ({loc})")
    except ValueError as e:
        # 源码里含 null 字节等情况会走到这
        return _fail(str(e))


def _check_json(content: str) -> SyntaxCheck:
    try:
        json.loads(content)
        return OK
    except json.JSONDecodeError as e:
        return _fail(f"{e.msg} (行 {e.lineno}, 列 {e.colno})")


def _check_toml(content: str) -> SyntaxCheck:
    try:
        tomllib.loads(content)
        return OK
    except tomllib.TOMLDecodeError as e:
        return _fail(str(e))


def _check_yaml(content: str) -> SyntaxCheck:
    """YAML 检查依赖 PyYAML。没装就跳过 —— 不为了检查语法而强加依赖。"""
    try:
        import yaml
    except ImportError:
        return OK

    try:
        yaml.safe_load(content)
        return OK
    except yaml.YAMLError as e:
        # PyYAML 的错误消息是多行的，压成一行免得刷屏
        return _fail(" ".join(str(e).split()))


# 扩展名 → 检查器。只登记「进程内可靠」的。
_CHECKERS = {
    ".py": _check_python,
    ".pyi": _check_python,
    ".json": _check_json,
    ".toml": _check_toml,
    ".yaml": _check_yaml,
    ".yml": _check_yaml,
}

# 认识但故意不查的语言 —— 记下来是为了让 check_syntax 的
# 「跳过」是明确决策而非疏漏，也方便后续补进程外检查。
_DEFERRED = {
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",    # node --check / tsc
    ".go",                                            # gofmt -e
    ".rs",                                            # rustc
    ".c", ".h", ".cpp", ".hpp",                       # cc -fsyntax-only
    ".html", ".htm", ".vue", ".svelte",               # 混合语法，别猜
    ".css", ".scss", ".less",
}


def check_syntax(path: str, content: str) -> SyntaxCheck:
    """按扩展名分派语法检查。未知/不检查的类型返回通过。

    保守放行的理由：这是个**门禁**，误拦的代价（卡住 agent）比漏放的
    代价（下一步才发现）更大。只在自己有把握的语言上拦。

    Args:
        path: 文件路径（相对或绝对），只看扩展名
        content: 即将写入的内容

    Returns:
        SyntaxCheck；.ok 为 False 时 .message 是可回灌给 agent 的错误
    """
    suffix = Path(path).suffix.lower()
    checker = _CHECKERS.get(suffix)
    if checker is None:
        return OK
    try:
        return checker(content)
    except Exception as e:                       # noqa: BLE001
        # 检查器自己崩了不能让写入失败 —— 门禁不能成为新的故障点
        return _fail(f"语法检查器异常({type(e).__name__}: {e})，请检查内容")


# ---------------------------------------------------------------------------
# 项目类型探测
# ---------------------------------------------------------------------------

# manifest 文件 → 技术栈 + 静默判定标记
#
# silent=True 表示「这个文件本身就代表一个项目根」——
# 用于跳过 .git/node_modules 下的无关 manifest。
_MANIFESTS: dict[str, str] = {
    "pyproject.toml": "python",
    "setup.py": "python",
    "requirements.txt": "python",
    "package.json": "node",
    "go.mod": "go",
    "Cargo.toml": "rust",
    "pom.xml": "java",
    "build.gradle": "java",
    "Gemfile": "ruby",
    "composer.json": "php",
}

# 技术栈 → 建议的验证命令（按成本从低到高）
#
# 这些命令**不在本模块执行** —— 只作为建议回灌给 agent 或由上层调度。
# 理由：它们要起进程、可能要几秒到几分钟，不适合放在每次写入的路径上。
VERIFY_HINTS: dict[str, list[str]] = {
    "python": ["python -m compileall -q .", "ruff check .", "python -m pytest -q"],
    "node": ["npx tsc --noEmit", "npm run lint", "npm test"],
    "go": ["gofmt -l .", "go vet ./...", "go test ./..."],
    "rust": ["cargo check", "cargo test"],
    "java": ["mvn -q compile", "mvn -q test"],
    "ruby": ["ruby -c", "bundle exec rspec"],
    "php": ["php -l", "composer test"],
}

# 技术栈 → 优先只验证「改过的文件」的命令（避免全量跑，见 verify_changes）
#
# 为什么必须区分这两套命令：全量命令的耗时随项目规模线性增长，
# 而 verify_changes 跑在每次提交前 —— 拿 pytest 全量去做提交门禁，
# 在稍大的仓库上就是「每提交一次等十分钟」，最后一定被人关掉。
# 优先跑改动文件，全量的那条留给 CI。
_TARGETED_HINTS: dict[str, list[str]] = {
    "python": ["python -m compileall -q {files}", "python -m pytest -q {files}"],
    "node": ["npx tsc --noEmit {files}"],
    "go": ["gofmt -l {files}", "go vet {files}"],
    "ruby": ["ruby -c {files}"],
    "php": ["php -l {files}"],
}

# 遍历时跳过的目录 —— 避免在大项目上浪费时间和误判
_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "env",
    ".tox", ".mypy_cache", ".pytest_cache", "dist", "build", "target",
    ".idea", ".vscode", "vendor",
}


def detect(root: str | Path, max_depth: int = 3) -> list[str]:
    """探测项目技术栈，按 manifest 文件判断。

    为什么看 manifest 而不是扫扩展名：
    一个 Python 项目里可能有一堆 .js（前端构建产物），
    反之亦然。manifest 才是「这个项目用什么构建」的权威声明。

    限制搜索深度：项目根通常在浅层，深挖只会捡到子目录的
    无关 manifest（如 node_modules 里的 package.json）。

    Args:
        root: 项目根目录
        max_depth: 最大搜索深度（默认 3）

    Returns:
        技术栈名列表（去重、按发现顺序）；识别不出返回空列表
    """
    root_path = Path(root)
    if not root_path.is_dir():
        return []

    found: list[str] = []
    try:
        _walk_for_manifests(root_path, root_path, 0, max_depth, found)
    except OSError:
        pass

    return found


def _walk_for_manifests(
    current: Path, root: Path, depth: int, max_depth: int, found: list[str]
) -> None:
    try:
        entries = sorted(current.iterdir())
    except OSError:
        return

    for entry in entries:
        if entry.is_file():
            stack = _MANIFESTS.get(entry.name)
            if stack and stack not in found:
                found.append(stack)
        elif entry.is_dir() and depth < max_depth:
            if entry.name in _SKIP_DIRS or entry.name.startswith("."):
                continue
            _walk_for_manifests(entry, root, depth + 1, max_depth, found)


def suggest_verify(root: str | Path, paths: list[str] | None = None) -> list[str]:
    """建议验证命令。

    两个信息源合并：
      1. 项目技术栈（detect 的 manifest 判定）→ 该技术栈的常规命令
      2. 本次改动的文件扩展名 → 补充该语言的检查

    第 2 条是对第 1 条的补充：在有 pyproject 的项目里改了个 .go 文件，
    detect 只会说 python，但改动本身提示也该查 go。

    Args:
        root: 项目根
        paths: 本次改动的文件路径（可选）

    Returns:
        建议命令列表（去重，保持成本从低到高）
    """
    stacks = detect(root)

    # 改动文件的扩展名 → 补充技术栈
    if paths:
        for p in paths:
            suffix = Path(p).suffix.lower()
            hint = _SUFFIX_TO_STACK.get(suffix)
            if hint and hint not in stacks:
                stacks.append(hint)

    commands: list[str] = []
    for stack in stacks:
        for cmd in VERIFY_HINTS.get(stack, []):
            if cmd not in commands:
                commands.append(cmd)
    return commands


# 扩展名 → 技术栈（用于从改动文件反推）
_SUFFIX_TO_STACK = {
    ".py": "python",
    ".pyi": "python",
    ".js": "node",
    ".jsx": "node",
    ".ts": "node",
    ".tsx": "node",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
}


def is_deferred(path: str) -> bool:
    """该文件的语法检查是否被有意推迟到进程外阶段。

    暴露这个是为了让上层能解释「为什么这个文件没被拦」。
    """
    return Path(path).suffix.lower() in _DEFERRED


def supported_extensions() -> list[str]:
    """当前能在写入路径上做进程内检查的扩展名。"""
    return sorted(_CHECKERS)


# ---------------------------------------------------------------------------
# 改动文件 → 定向验证命令
# ---------------------------------------------------------------------------

# 跑验证时跳过的改动文件 —— 它们不影响「代码能不能跑」，
# 却常出现在 diff 里（agent 顺手改了 README / 加了个缓存目录）。
_VERIFY_IGNORE_SUFFIX = {
    ".md", ".rst", ".txt", ".log", ".lock", ".snap",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf",
    ".csv", ".parquet", ".db", ".sqlite",
}


def _is_verifiable(path: str) -> bool:
    """这个改动文件值不值得为它跑验证。"""
    p = Path(path)
    if p.suffix.lower() in _VERIFY_IGNORE_SUFFIX:
        return False
    if p.suffix.lower() not in _SUFFIX_TO_STACK:
        return False
    # 目录都在 _SKIP_DIRS 里的文件同样跳过（改的是缓存/构建产物）
    return not any(part in _SKIP_DIRS for part in p.parts[:-1])


def suggest_targeted(root: str | Path, paths: list[str]) -> list[str]:
    """只针对「改动的文件」生成验证命令 —— verify_changes 用这套。

    与 suggest_verify 的区别：suggest_verify 回答「这个项目该跑什么」，
    本函数回答「这次改动该跑什么」。前者可能返回 `python -m pytest -q`（全量），
    后者永远把它收窄到具体文件。

    命令里的 `{files}` 占位符由调用方替换为实际文件列表 —— 本模块不拼
    命令行，因为「怎么在 shell 里安全地传一串文件名」是调用方的知识
    （Windows 用 PowerShell 引号、Linux 用 shlex，二者不通用）。
    """
    if not paths:
        return []

    stacks: list[str] = []
    for p in paths:
        if not _is_verifiable(p):
            continue
        stack = _SUFFIX_TO_STACK.get(Path(p).suffix.lower())
        if stack and stack in _TARGETED_HINTS and stack not in stacks:
            stacks.append(stack)

    commands: list[str] = []
    for stack in stacks:
        for cmd in _TARGETED_HINTS.get(stack, []):
            if cmd not in commands:
                commands.append(cmd)
    return commands
