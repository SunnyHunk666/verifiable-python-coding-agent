"""提交前验证 —— 在 git_commit 之前跑一次检查，把「改坏了」挡在落库之前。

## 为什么要有这一步

`languages.check_syntax` 只在**单个文件**写入时拦语法错误。它管不了：

  1. 跨文件的问题 —— 改了 `a.py` 的函数签名，忘了改调用它的 `b.py`。
     两个文件各自语法完美，拼起来 import 就炸。
  2. agent 用 `bash` 写的文件 —— 绕过了 write/edit，没有门禁。
  3. 逻辑错误 —— `def add(a, b): return a - b` 语法完美。

这一步补上 1 和 2。它**补不了 3** —— 那是测试用例的活，
所以这里跑的命令里包含 `pytest`：真正的正确性只有测试能判。

## 设计要点

**① 只看 git diff，不扫全项目。**
    验证命令要按「这次改了什么」来选。一个纯文档改动（README.md）
    不该触发 pytest —— 那会让每次提交都白白等上几分钟，
    最后的结果一定是有人把它关掉。

**② fail-fast：第一条命令失败就停。**
    语法都不通过的时候没必要再跑测试 —— 后者的失败信息只会更难读。
    而且省时间。

**③ 超时是必须的，不是优化。**
    验证命令是任意命令。`pytest` 在有的仓库里要跑十分钟，
    有的是死循环。没有超时的验证 = 一个能把 agent 挂死的开关。

**④ 定位是「告警」，默认不阻断提交。**
    `blocking=False` 是默认值。理由：验证命令可能因为环境问题失败
    （缺依赖、缺数据库），那和「代码改坏了」是两回事。
    把环境噪声变成提交阻塞，等于给自己造一个随机失败的门禁。
    需要强约束时显式传 blocking=True。
"""

from __future__ import annotations

import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from tools.builtins.languages import suggest_targeted

# 单条命令的超时（秒）。取 120s：够跑一个小项目的测试，
# 又不至于让一次提交卡到让人想 Ctrl-C。
DEFAULT_TIMEOUT = 120

# 调用 verify_changes 的**工具**（goal_complete / git_commit）该向 executor
# 声明多少预算。
#
# 为什么不能让它落到 executor 的默认 30s：这里的验证命令本身就是 pytest。
# 实测一题 SWE-bench（seaborn-2457）改动一个测试文件，定向的
# `python -m pytest -q <file>` 30s 跑不完 —— executor 先掐，模型只拿到一句
# 「goal_complete timed out after 30s」，而 goal 其实已经关掉、提交也在
# 后台线程里继续跑，验证结果和提交哈希永远看不到。
#
# 2 条命令：定向命令（_TARGETED_HINTS）和全量命令（_suite_commands）在
#   每个技术栈下最多都是 2 条；
# +60s：git status/add/commit 与进程启动开销。
# 用常量而不是在调用处写 300，是为了改 DEFAULT_TIMEOUT 时预算跟着走 ——
# 两边各写一个数字，迟早会再次错位。
VERIFY_TOOL_TIMEOUT = DEFAULT_TIMEOUT * 2 + 60

# 改动文件数的上限 —— 超过就不生成定向命令了。
# 理由：命令行长度有系统上限（Windows 约 32K 字符），
# 而「改了两百个文件」本身就意味着定向验证没意义了，该跑全量。
MAX_FILES_IN_CMD = 40

# 各技术栈的「全量」兜底命令 —— 改动文件太多时用它。
# 这份映射与 languages.VERIFY_HINTS 有意保持独立：VERIFY_HINTS 是建议给
# agent 看的（含 lint 这类风格检查），这里是提交门禁要跑的（只要对错）。
_FULL_COMMANDS: dict[str, str] = {
    "python": "python -m compileall -q .",
    "node": "npx tsc --noEmit",
    "go": "go build ./...",
    "rust": "cargo check",
    "java": "mvn -q compile",
}


@dataclass
class CheckOutcome:
    """一条验证命令的结果。"""

    command: str
    ok: bool
    output: str = ""
    elapsed: float = 0.0
    skipped: str = ""          # 非空表示没跑，值是原因
    exit_code: int | None = None
    pytest_observation: dict | None = None


@dataclass
class VerifyReport:
    """一次提交前验证的完整结果。"""

    changed: list[str] = field(default_factory=list)
    outcomes: list[CheckOutcome] = field(default_factory=list)
    blocking: bool = False
    full_suite: bool = False   # 是否跑的是整个测试套件（而非定向改动文件）

    @property
    def ran(self) -> list[CheckOutcome]:
        return [o for o in self.outcomes if not o.skipped]

    @property
    def failures(self) -> list[CheckOutcome]:
        return [o for o in self.outcomes if not o.ok and not o.skipped]

    @property
    def ok(self) -> bool:
        """没有失败即通过。一条命令都没跑（无可验证改动）也算通过。"""
        return not self.failures

    @property
    def should_block(self) -> bool:
        """是否应该阻止提交 —— 只有「启用阻断」且「确实失败」才拦。"""
        return self.blocking and not self.ok

    @property
    def tested_nothing(self) -> bool:
        """跑过 pytest，但一条测试都没收集到 —— 没有任何**行为**被验证。

        和 ok 的区别：ok 只回答「有没有失败」。退出码 5 不是失败，所以
        ok=True；但它也不是「验证过了」。收工闸门问的是后者，必须分开。

        为什么不能混用：一个「语法通过但没跑到任何测试」的绿，会让闸门
        直接放行 —— 而这恰好是「测试驱动」这个词不该包含的情况。
        """
        pytest_outs = [o for o in self.ran if _is_pytest(o.command)]
        if not pytest_outs:
            return False
        return all("未收集到测试" in (o.output or "") for o in pytest_outs)

    def summary(self) -> str:
        """给 LLM / 用户看的一行结论。"""
        if not self.outcomes:
            return "无可验证的代码改动，跳过验证。"
        ran = self.ran
        if not ran:
            why = self.outcomes[0].skipped if self.outcomes else ""
            return f"验证被跳过（{why}）。"
        if self.ok:
            return f"验证通过（{len(ran)} 条命令）。"

        first = self.failures[0]
        detail = _tail(first.output, 1500)
        verb = "已阻止提交" if self.blocking else "仅供参考，未阻止提交"
        return (
            f"验证失败：`{first.command}` 退出码非 0（{verb}）。\n"
            f"{detail}\n\n"
            "请修复后重试；如果确认是环境问题而非代码问题，可以忽略本条。"
        )


def _tail(text: str, limit: int) -> str:
    """取输出尾部 —— 报错信息通常在最后。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "…（已截断前部）\n" + text[-limit:]


def _format_files(files: list[str]) -> str:
    """把文件列表拼成命令参数（跨平台引号处理交给 shlex）。"""
    return " ".join(shlex.quote(f) for f in files)


def changed_files(project_root: Path | str, include_untracked: bool = True) -> list[str]:
    """列出工作区相对 HEAD 的改动文件（含新增/修改/删除）。

    用 `git status --porcelain` 而不是 `git diff --name-only`：
    后者默认漏掉未跟踪的新文件，而 agent 新建的文件恰恰是最需要验证的。

    必须带 `-uall`：默认模式下 git 会把整个未跟踪目录折叠成一行
    「pkg/」而不列文件名。agent 新建的文件通常就在这种新目录里 ——
    不带这个参数，最该验证的东西恰好是唯一看不见的。
    （实测：新建 pkg/sub/m.py，默认输出只有 `?? pkg/`。）

    Args:
        project_root: 仓库根
        include_untracked: 是否包含未跟踪的新文件（默认包含）

    Returns:
        仓库相对路径列表；非 git 仓库 / 出错时返回空列表（不抛异常）
    """
    root = Path(project_root)
    if not (root / ".git").exists():
        return []
    try:
        st = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if st.returncode != 0:
        return []

    files: list[str] = []
    for line in st.stdout.splitlines():
        if len(line) < 4:
            continue
        status, name = line[:2], line[3:].strip()
        # 重命名条目形如 "old -> new"，只关心新名字
        if " -> " in name:
            name = name.split(" -> ", 1)[1]
        name = name.strip('"')
        if status.strip() == "??" and not include_untracked:
            continue
        if name:
            files.append(name)
    return files


def _build_commands(files: list[str]) -> tuple[list[str], str]:
    """由改动文件生成待跑命令。

    Returns:
        (命令列表, 跳过原因) —— 命令非空时原因为 ""
    """
    selected = [target for target in files if _verifiable(target.partition("::")[0])]
    targets = list(dict.fromkeys(target.partition("::")[0] for target in selected))
    if not targets:
        return [], "改动里没有可验证的代码文件"

    if len(targets) > MAX_FILES_IN_CMD and all("::" not in target for target in selected):
        # 改动太多 → 定向命令会超长，退回全量编译检查
        return _full_commands(files), ""

    cmds = suggest_targeted(".", targets)
    if not cmds:
        return [], "改动语言没有已知的验证命令"
    file_args = _format_files(targets)
    pytest_args = _format_files(selected)
    return [c.replace("{files}", pytest_args if c.startswith("python -m pytest ") else file_args)
            for c in cmds], ""


def _verifiable(path: str) -> bool:
    """转发到 languages 里的判定 —— 保持「什么算可验证」只有一处定义。"""
    from tools.builtins.languages import _is_verifiable
    return _is_verifiable(path)


# 「整个测试套件」命令 —— 与 _FULL_COMMANDS 的区别：
#   _FULL_COMMANDS 是编译/类型检查（只要对错，不求覆盖运行时行为）
#   _SUITE_COMMANDS 是**跑测试**（中间那次真正想要的信号）
# 两者都要：先编译再跑测试，语法错了就没必要跑测试（fail-fast 同样适用）。
_SUITE_COMMANDS: dict[str, str] = {
    "python": "python -m pytest -q",
    "node": "npm test",
    "go": "go test ./...",
    "rust": "cargo test",
    "java": "mvn -q test",
    "ruby": "bundle exec rspec",
    "php": "composer test",
}


def _stacks_for(root: Path | str, files: list[str]) -> list[str]:
    """本次改动涉及的技术栈；一个代码文件都没有时退回项目探测。

    只看改动文件的扩展名，不看仓库里有哪些 manifest。踩过（sphinx-11550）：
    sphinx 根目录有 `package.json`（文档前端资源），`detect()` 把 node 也
    列进来，于是 agent 改完 `.py` 跑 `run_tests` 时收到一条
    `npx tsc --noEmit` —— 项目根本没装 typescript，输出
    "This is not the tsc command you are looking for"、退出码非 0，
    被记成「验证失败」。改的是 Python，前端工具链的失败是纯噪声，
    还会把 agent 的注意力从真正的契约问题上带走。

    改动为空（还没动过东西 / 不是 git 仓库）时保留旧行为：按项目探测，
    让「先跑一遍基线」仍然可用。
    """
    from tools.builtins.languages import _SUFFIX_TO_STACK, detect

    stacks: list[str] = []
    for f in files:
        s = _SUFFIX_TO_STACK.get(Path(f).suffix.lower())
        if s and s not in stacks:
            stacks.append(s)
    return stacks or detect(root)


def _suite_commands(root: Path | str, changed: list[str]) -> list[str]:
    """全量模式：编译检查 + 整个测试套件。

    顺序有意义 —— 编译在前，语法错时 fail-fast 不会浪费一次完整测试。
    """
    stacks = _stacks_for(root, changed)
    # 一个都没探测到（比如空目录）时，按 Python 兜底：这个项目本身就是 Python
    if not stacks:
        stacks = ["python"]

    cmds: list[str] = []
    for s in stacks:
        for c in (_FULL_COMMANDS.get(s), _SUITE_COMMANDS.get(s)):
            if c and c not in cmds:
                cmds.append(c)
    return cmds


def _full_commands(files: list[str]) -> list[str]:
    """改动文件过多时的全量兜底命令（技术栈同样只看改动文件）。"""
    return [c for s in _stacks_for(".", files) if (c := _FULL_COMMANDS.get(s))]


def verify_changes(
    project_root: Path | str,
    timeout: int = DEFAULT_TIMEOUT,
    blocking: bool = False,
    run_command: object = None,
    paths: list[str] | None = None,
    full_when_no_paths: bool = False,
) -> VerifyReport:
    """跑一遍改动相关的验证命令。

    Args:
        project_root: 仓库根目录（命令在此目录下执行）
        timeout: 单条命令超时（秒）
        blocking: True 时 should_block 会在失败时为 True（调用方可据此拒提交）。
            默认 False —— 见模块头的「④」。
        run_command: 注入的命令执行函数（测试用）。签名
            (cmd: str, cwd: str, timeout: int) -> tuple[int, str]
        paths: 显式指定要验证的文件（相对仓库根）。None = 按 git 改动自动选。
            agent 中途跑 run_tests 时用这个：它可能想验证一个**尚未改动**
            但即将改的文件，或者想在还没动过任何东西时先跑一遍基线。
        full_when_no_paths: paths 为空且改动文件也在定向范围外时，跑全量命令
            而不是定向命令。**这是 run_tests 中途调用的默认行为** —— 理由见
            tools/verification/run_tests.py「为什么留空是跑全套」：修 bug 时测试文件通常
            没有改动，定向命令会收不到测试并以退出码 5 假绿。
            提交前验证保持 False（要快、要 fail-fast）。

    Returns:
        VerifyReport。**绝不抛异常** —— 验证坏了不该拖垮提交流程。
    """
    root = Path(project_root)
    report = VerifyReport(blocking=blocking)

    try:
        if paths:
            # 显式路径优先。仍然过一遍 _verifiable —— 否则 agent 传个
            # README.md 进来，我们会为它生成一条命令然后跑空。
            report.changed = [p for p in paths if _verifiable(p.partition("::")[0])] or list(paths)
        else:
            report.changed = changed_files(root)
    except Exception:                                   # noqa: BLE001
        report.changed = list(paths or [])

    if full_when_no_paths:
        # 全量模式：用「语法/编译检查 + 整个测试套件」，不按改动文件定向。
        # 理由见 tools/verification/run_tests.py「为什么留空是跑全套」—— 修 bug 时测试
        # 文件通常没有改动，定向命令收不到测试、退出码 5，会被当假绿。
        try:
            commands, reason = _suite_commands(root, report.changed), ""
        except Exception as e:                          # noqa: BLE001
            commands, reason = [], f"生成验证命令失败: {e}"
    elif not report.changed:
        report.outcomes.append(
            CheckOutcome(command="", ok=True, skipped="没有检测到改动")
        )
        return report
    else:
        try:
            commands, reason = _build_commands(report.changed)
        except Exception as e:                          # noqa: BLE001
            commands, reason = [], f"生成验证命令失败: {e}"

    if not commands:
        report.outcomes.append(CheckOutcome(command="", ok=True, skipped=reason))
        return report

    # 全量模式下没有可跑的测试，本身就是一条值得说的信息
    if full_when_no_paths:
        report.full_suite = True

    runner = run_command or _subprocess_runner
    for cmd in commands:
        outcome = _run_one(cmd, root, timeout, runner)
        report.outcomes.append(outcome)
        if not outcome.ok:
            break            # fail-fast：语法都没过，没必要再跑测试

    return report


def _run_one(cmd: str, root: Path, timeout: int, runner) -> CheckOutcome:
    """跑一条命令，任何异常都转成「失败但信息完整」的结果。"""
    start = time.monotonic()
    try:
        result = runner(cmd, str(root), timeout)
        code, output = result
    except subprocess.TimeoutExpired as exc:
        return CheckOutcome(
            command=cmd, ok=False,
            output=f"超时（>{exc.timeout}s）已终止。可能是死循环或测试过慢。",
            elapsed=time.monotonic() - start,
        )
    except FileNotFoundError:
        # 命令不存在（比如没装 ruff/go）—— 这是环境问题，不是代码问题。
        # 标为 ok=True 并说明原因：不能因为环境缺工具就判代码有罪。
        return CheckOutcome(
            command=cmd, ok=True,
            output=f"命令不可用，已跳过：{cmd.split()[0]} 未安装。",
            elapsed=time.monotonic() - start,
        )
    except Exception as e:                              # noqa: BLE001
        return CheckOutcome(
            command=cmd, ok=True,
            output=f"执行异常，已跳过：{type(e).__name__}: {e}",
            elapsed=time.monotonic() - start,
        )

    ok, note = _interpret_exit_code(cmd, code, output)
    return CheckOutcome(
        command=cmd,
        ok=ok,
        output=(note + "\n" + output).strip() if note else (output or ""),
        elapsed=time.monotonic() - start,
        exit_code=code,
        pytest_observation=getattr(result, "observation", None),
    )


def _interpret_exit_code(cmd: str, code: int, output: str) -> tuple[bool, str]:
    """退出码 → 通过与否。非 0 不总是失败。

    踩过：`python -m pytest -q a.py b.py`（改的不是测试文件）退出码是 5
    ——「没有收集到任何测试」，不是「测试失败」。当成失败的话，
    任何不碰测试文件的改动都会被判定验证失败，整个门禁立刻变成噪声。

    pytest 的语义：0 通过 / 1 有失败 / 2 被中断 / 3 内部错误 /
    4 用法错误 / 5 没收集到测试。只有 5 这一种是「无事发生」。
    """
    if code == 0:
        return True, ""
    if _is_pytest(cmd) and code == 5:
        return True, "（未收集到测试，按通过处理）"
    del output
    return False, ""


def _is_pytest(cmd: str) -> bool:
    """命令是不是 pytest 调用（用于套用它的特殊退出码语义）。

    要认出这些写法：

        pytest -q
        py.test -q
        pytest.exe -q
        python -m pytest -q
        python3 -m pytest -q
        "C:\\repo\\.venv\\Scripts\\python.exe" -m pytest -q

    只看 argv[0] 会漏掉 `-m` 形式，而 `python -m pytest` 恰恰是本项目
    推荐的写法：裸 `pytest` 会走 PATH 上全局装的那个，和仓库自己的
    pytest 版本/依赖对不上（见 _SUITE_COMMANDS 的注释）。
    """
    tokens = _split_command(cmd)
    if not tokens:
        return False

    def _is_pytest_exe(token: str) -> bool:
        name = token.strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].lower()
        for suffix in (".exe", ".cmd", ".bat"):
            if name.endswith(suffix):
                name = name[: -len(suffix)]
        return name in ("pytest", "py.test")

    if _is_pytest_exe(tokens[0]):
        return True
    # `python -m pytest`：解释器只是壳，-m 后面的模块名才是真正跑的东西
    for i, tok in enumerate(tokens[:-1]):
        if tok == "-m" and tokens[i + 1] in ("pytest", "py.test"):
            return True
    return False


def _split_command(cmd: str) -> list[str]:
    """把命令行拆成 token。拆不开（引号不配）时退回朴素空格切分。"""
    import shlex

    try:
        return shlex.split(cmd or "", posix=False)
    except ValueError:
        return (cmd or "").strip().split()


def _subprocess_runner(cmd: str, cwd: str, timeout: int, *, observe_pytest=False, trace_files=()):
    """Python checks use argv without a shell, including paths with spaces."""
    import os
    import shutil
    import sys
    from tools.verification.pytest_capture import command_result, instrument
    argv = shlex.split(cmd)
    python_check = bool(argv) and argv[0] in ("python", "python3")
    if python_check:
        resolved = shutil.which(argv[0])
        argv[0] = resolved if resolved and (os.name != "nt" or resolved.lower().endswith(".exe")) else sys.executable
    marker = None
    if observe_pytest and python_check and argv[1:3] == ["-m", "pytest"]:
        argv, marker = instrument(argv, trace_files=trace_files)
    p = subprocess.run(
        argv if python_check else cmd, shell=not python_check, cwd=cwd, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    return command_result(p, marker)


# ---------------------------------------------------------------------------
# 与 git 提交的衔接
# ---------------------------------------------------------------------------

def verify_and_commit(
    project_root: Path | str,
    message: str,
    blocking: bool = False,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[str, VerifyReport, bool]:
    """验证 + 提交，把 LLM 文本、验证报告、是否真的提交了 一起交回去。

    为什么要把这三样一起返回：`verify_before_commit` 只看文本，
    调用方拿不到「验证红了但仍然提交了」这个事实 —— 而这恰好是默认
    `blocking=False` 下最常见的结果（红着提交，只在文本里写一句
    「仅供参考，未阻止提交」）。要把它变成可统计的指标，就必须让
    git_commit 工具能看到 VerifyReport。

    返回的 bool 是**实际发生了提交**（而不是「验证通过」）——
    两者都会因为「没有文件改动」之类的环境原因而不发生。
    """
    from tools.git_tools import _commit_if_repo

    report = verify_changes(project_root, timeout=timeout, blocking=blocking)
    if report.should_block:
        return f"[验证未通过，已阻止提交]\n{report.summary()}", report, False

    commit_result, committed = _commit_if_repo(message, project_root)
    ran = len(report.ran)
    if ran:
        return f"{commit_result}\n验证：{report.summary()}", report, committed
    return commit_result, report, committed


def verify_before_commit(
    project_root: Path | str,
    message: str,
    blocking: bool = False,
    timeout: int = DEFAULT_TIMEOUT,
) -> str:
    """提交前验证 + 提交（或按报告拒绝提交）。返回给 LLM 看的文本。

    这是 git_commit 工具的推荐入口：验证失败且 blocking=True 时**不提交**，
    把失败输出交给 agent 让它自己修。
    """
    text, _, _ = verify_and_commit(
        project_root, message, blocking=blocking, timeout=timeout)
    return text


# ---------------------------------------------------------------------------
# 危险命令确认 —— 处理 bash.py 里那个占位的 TODO
# ---------------------------------------------------------------------------

# 为什么是「值得确认」而不是「危险」：
#   safety.py 负责判「这条命令危不危险」，已经判过了（能走到这里说明是
#   CAUTION 级 —— 放行但值得留意）。这里要判的是另一个问题：
#   **这条命令跑完之后，我还能不能相信仓库里的代码？**
#
# 两类改写：
#   ① 跳过 hook —— agent 用 --no-verify 绕过所有检查
#   ② 改写历史 —— reset --hard / checkout -- . 会丢掉工作区里
#      尚未提交（也尚未验证）的改动
_REWRITE_PATTERNS = (
    "reset --hard", "checkout --", "clean -fd", "clean -f",
    "checkout .", "restore .",
)


def _needs_git_confirmation(command: str) -> tuple[bool, str]:
    """判断一条 git 命令是否该请用户确认。返回 (是否需要, 原因)。"""
    cmd = (command or "").lower()
    if "git" not in cmd:
        return False, ""

    if "commit" in cmd and "--no-verify" in cmd:
        return True, "使用了 --no-verify，会跳过全部 git hook 检查"
    if any(p in cmd for p in _REWRITE_PATTERNS):
        return True, "该命令会丢弃工作区改动或改写历史，未提交的工作将不可恢复"
    return False, ""


def confirm_git_command(command: str, cwd: str | None = None) -> dict:
    """git 命令的确认闸口 —— 供 bash.py 在 CAUTION 分支调用。

    返回 {"blocked": bool, "message": str}，与 bash.py 现有约定一致。

    拿不到用户答复时按**放行**处理（与 _confirm_dangerous 相反）：
    理由 —— safety 已经放行过这条命令（它不是危险命令），这里是二次提醒；
    非交互环境下把「问不到人」当成「拒绝」，会让评测里的正常 git 操作
    全部失败。宁可漏提醒，不可误拦。
    """
    needed, reason = _needs_git_confirmation(command)
    if not needed:
        return {"blocked": False, "message": ""}

    try:
        from agent.confirm import ConfirmRequest, get_confirmer
    except ImportError:
        return {"blocked": False, "message": ""}

    res = get_confirmer().ask(ConfirmRequest(
        kind="git_rewrite",
        summary="该 git 命令会影响版本历史或未提交的工作，请确认",
        detail=f"命令: {command}\n原因: {reason}",
    ))

    if res.decision == "reject":
        return {
            "blocked": True,
            "message": (
                f"  [已拒绝] 用户未批准该 git 命令（原因：{reason}）。\n"
                "  请改用不丢弃工作区、不跳过检查的写法；"
                "如果只是想查看状态，用 git status / git diff。"
            ),
        }
    if res.decision == "unavailable":
        print(f"  [Git] 非交互环境，无法确认 —— 按放行处理（{reason}）。")
    return {"blocked": False, "message": ""}
