"""命令执行工具 — 跨平台自适应

自动检测运行环境（Git Bash / PowerShell / cmd / 原生 bash），
用正确的 shell 执行命令，并在工具描述中告知 LLM 当前环境约束。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import shutil
from pathlib import Path


DEFAULT_MAX_BYTES = 30 * 1024
DEFAULT_MAX_LINES = 2000

# 调用方没传 timeout 时的默认预算（秒）。
# 为什么必须有：executor 只负责「不再等」，它不会杀子进程 —— 不传 timeout
# 时旧行为是 30s 后返回一句无输出的 "Tool 'bash' timed out"，pytest 还在
# 后台跑、结果被丢弃（2026-11-05 三次运行里 2 次命中）。给一个默认值，
# 超时就由 bash 自己先触发，返回 exit_code=-1 + "Command timed out after N
# seconds"，模型能据此判断是缩小范围还是要更多时间。
# 取值权衡：够跑单文件/子目录测试，又不至于让一条卡死的命令占掉太多任务预算。
DEFAULT_TIMEOUT = 300

# WSL 桩程序会转发到 WSL 里的 /bin/bash，如果 WSL 没装 Linux 发行版就会挂。
# 输出里出现这个关键词说明命中了 WSL 桩，需要切到 PowerShell 重试。
_WSL_ERROR_MARKER = "WSL"


# ---------------------------------------------------------------------------
# 环境检测（模块加载时执行一次）
# ---------------------------------------------------------------------------

def _find_git_bash() -> str | None:
    """定位真正的 Git Bash bash.exe，排除 WSL 桩。

    检测策略：
    1. 优先扫描已知 Git 安装路径
    2. 用 shutil.which 补充扫描
    3. 跳过 C:\\Windows 下的 WSL 桩
    4. 测试候选 bash 能否正常执行
    """
    candidates = [
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
        r"C:\Git\bin\bash.exe",
    ]

    # which 可能返回 WSL 桩或其他 bash，排到已知路径之后
    found = shutil.which("bash")
    if found:
        candidates.append(found)

    seen = set()
    for p in candidates:
        p = str(Path(p).resolve())
        if not p or p in seen:
            continue
        seen.add(p)

        if not Path(p).exists():
            continue

        # 跳过 C:\\Windows 下的 WSL 桩
        if _is_under_windows_dir(p):
            continue

        # 验证能真正执行
        if _verify_bash(p):
            return p

    return None


def _is_under_windows_dir(p: str) -> bool:
    """判断路径是否在 C:\\Windows 下（WSL 桩、System32 里各种假 bash）。"""
    try:
        return Path(p).resolve().parts[:2] == ("C:\\", "Windows")
    except Exception:
        return False


def _verify_bash(bash_path: str) -> bool:
    """快速验证 bash 能否执行基本命令。"""
    try:
        result = subprocess.run(
            [bash_path, "-c", "echo OK"],
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            errors="replace",
        )
        output = (result.stdout + result.stderr).upper()
        # 排除 WSL 桩：能跑但输出不带 WSL 错误
        if _WSL_ERROR_MARKER in output:
            return False
        return result.returncode == 0 and "OK" in result.stdout
    except Exception:
        return False


def _find_powershell() -> str | None:
    """定位 powershell.exe。"""
    candidates = [
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe",
    ]
    found = shutil.which("powershell.exe")
    if found:
        candidates.insert(0, found)
    for p in candidates:
        if p and Path(p).exists():
            return p
    return None


def _detect_environment() -> dict:
    """检测当前运行环境。

    优先级：
      Windows: Git Bash > PowerShell > cmd
      Linux/macOS: /bin/bash
    """
    info = {
        "os": sys.platform,
        "shell_name": None,
        "shell_cmd": None,    # subprocess.run 的 args（list 模式）
        "use_shell": False,
        "hints": [],
    }

    if sys.platform == "win32":
        # 1. 优先 Git Bash
        bash_path = _find_git_bash()
        if bash_path:
            info["shell_name"] = "bash (Git Bash on Windows)"
            info["shell_cmd"] = [bash_path, "-c"]
            info["use_shell"] = False
            info["hints"] = [
                "你运行在 Windows + Git Bash 环境下",
                "使用 Unix/POSIX 风格命令: ls, grep, find, cat, wc 等均可正常使用",
                "路径使用正斜杠，例如 d:/projects/repo/tools",
                "避免使用 PowerShell 语法 (Get-ChildItem, Select-String 等)",
                "避免使用 cmd 内置命令 (dir, type, findstr 等)",
                # 划边界：上面说了 find 能用，但没说不能从根目录全盘搜。
                # 实测 agent 写 `find / -name "fixtures.py"` 全盘扫描，
                # 30s 超时（2026-09-13，5221/5254 各出现多次）。
                "搜索文件请限定在工作目录或具体子目录内；"
                "不要从 / 或盘符根目录（如 /c/、D:/）递归全盘搜索 —— 会超时",
                "Git Bash 的 /tmp 映射到 Windows 临时目录，与其他工具"
                "（read/write/edit）对 /tmp 的解释不一致，两边不要混用",
            ]
            return info

        # 2. 无 Git Bash → PowerShell
        ps_exe = _find_powershell()
        if ps_exe:
            info["shell_name"] = "PowerShell (Windows)"
            info["shell_cmd"] = [ps_exe, "-NoProfile", "-NonInteractive", "-Command"]
            info["use_shell"] = False
            info["hints"] = [
                "你运行在 Windows PowerShell 环境下",
                "列出文件: Get-ChildItem 或 dir（不要用 ls，它只是 Get-ChildItem 的别名，参数不同）",
                "搜索内容: Select-String（不要用 grep）",
                "搜索文件: Get-ChildItem -Recurse -Filter '*.py'（不要用 find）",
                "计数: (Get-ChildItem | Measure-Object).Count（不要用 wc -l）",
                "读文件头: Get-Content file -TotalCount 10（不要用 head）",
                "路径使用反斜杠或正斜杠均可",
                "注意: && 和 || 在 Windows PowerShell 5.1 中不可用，用 ; if ($?) { ... } 代替",
                "搜索文件请限定在工作目录或具体子目录内，不要从盘符根目录全盘搜索 —— 会超时",
            ]
            return info

        # 3. 最后兜底 — cmd.exe
        info["shell_name"] = "cmd.exe (Windows)"
        info["shell_cmd"] = None
        info["use_shell"] = True
        info["hints"] = [
            "你运行在 Windows cmd.exe 环境下",
            "列出文件: dir（不要用 ls）",
            "搜索内容: findstr（不要用 grep）",
            "读文件: type（不要用 cat）",
            "路径使用反斜杠",
            "&& 和 || 可用",
            "搜索文件请限定在工作目录或具体子目录内，不要从盘符根目录全盘搜索 —— 会超时",
        ]

    else:
        # Linux / macOS
        info["shell_name"] = f"bash ({sys.platform})"
        info["shell_cmd"] = None
        info["use_shell"] = True
        info["hints"] = [
            f"你运行在 {sys.platform} 环境下，使用标准 Unix/POSIX 命令",
        ]

    return info


_ONLINE_SCRATCH_EXAMPLE = [
    "```bash",
    "pip download pytest==7.1.3 -d _scratch/pt",
    "unzip -o _scratch/pt/pytest-7.1.3-py3-none-any.whl -d _scratch/pt/x",
    "```",
    "```",
    "read _scratch/pt/x/_pytest/nodes.py      ← 其他工具也读得到",
    "```",
]

_OFFLINE_SCRATCH_EXAMPLE = [
    "```bash",
    "python -m pytest _scratch/test_repro.py -q",
    "```",
    "```",
    "read _scratch/test_repro.py      ← 其他工具也读得到",
    "```",
]


def get_environment_prompt() -> str:
    """生成注入 system prompt 的「运行环境」段落。

    为什么需要它（2026-09-13 实测）：
        原先环境信息**只出现在 bash 工具的 description 里**。agent 调 read
        的那一刻根本看不到「这是 Windows」，于是写下 read("/tmp/r620.py") ——
        在它眼里这是个完全合理的路径。

        把环境提到 system prompt 后，**所有工具都受益**，而不是逐个工具
        打补丁修错误文案（实测那样做只会让错误转移到别的工具）。

    纯 stdlib，无外部依赖，可在 create_agent 里安全 import。
    """
    lines = [
        "",
        "## 运行环境",
        "",
        f"- 操作系统: {_platform_name()}",
        f"- Shell: {_ENV['shell_name'] or '未知'}",
        f"- 路径分隔符: {os.sep}",
    ]
    # 断网必须写在 system prompt 里，而不是等模型试一次 curl 才知道：
    # 实测 22/58 道题真的访问过外网，其中不少是**先搜再抄**。
    # 让它自己撞一次墙，代价是 1 轮 + 一次失败重试，还会留下去网上找答案的念头。
    try:
        from tools.execution.offline import enabled as _offline
        _is_offline = _offline()
    except ImportError:
        _is_offline = False
    if _is_offline:
        lines += [
            "",
            "**本环境没有外网。** curl / wget / pip install / git fetch / "
            "urllib / requests 一律不可用（会被直接拒绝）。",
            "只能依靠工作目录里已有的代码、`read`/`grep`/`find` 和本地命令。"
            "不要尝试联网找答案，那只会浪费一轮。",
        ]
    if sys.platform == "win32":
        lines += [
            "",
            "**这是 Windows 环境，不是 Linux。** 以下路径在本环境中不存在"
            "或语义不一致，不要使用：",
            "- `/tmp`、`/var`、`/home`、`~` —— Unix 绝对路径，这里没有",
            "- 任何以 `/` 开头的路径 —— 会被解析到当前盘符根目录，通常不是你想要的",
            "",
            "**文件路径一律用相对路径（相对于工作目录）或完整的 Windows 路径"
            "（如 `D:\\\\dir\\\\file.py`）。**",
            "",
            "### ⚠️ 临时工作区：用 `_scratch/`，不要用 `/tmp`",
            "",
            "需要临时工作区（放中间产物、跑一次性脚本）时，"
            "**用工作目录下的 `_scratch/`**：",
            "",
            # 联网时的例子本来就是「下载源码来看」—— 断网时这条例子等于
            # 教模型去做一件必然被拒的事，必须换成本地能跑通的写法。
            *(_OFFLINE_SCRATCH_EXAMPLE if _is_offline else _ONLINE_SCRATCH_EXAMPLE),
            "",
            "`_scratch/` 已经建好了。**为什么不能用 `/tmp`**：",
            "",
            "- `/tmp` 在 bash 里**确实能用**（Git Bash 会把它映射到系统临时目录），",
            "  但它和 `read`/`write`/`edit` 看到的 `/tmp` **不是同一个目录** ——",
            "  你在 bash 里写进 `/tmp/x` 的文件，用 `read` 去读会报 `File not found`。",
            "- 这是**唯一一处** shell 和文件工具不一致的地方，其他路径都正常。",
            "- 所以规则很简单：**要跨工具访问的临时文件，一律放 `_scratch/`**。",
            "",
            "只写「不要用 /tmp」而不给替代写法，模型会继续用 /tmp。",
            "实测给出替代目录后仍有残留，所以 bash 工具会在检测到 `/tmp` 时"
            "**当场提醒**（见工具返回的 `[提示]`）。",
        ]
    lines += [
        "",
        "**搜索文件时限定在工作目录内**，不要从 `/` 或盘符根目录递归全盘搜索"
        "—— 会超时（实测 30s 超时）。",
        "",
    ]
    # 评测沙盒：把边界说在前面，别让 agent 用一轮失败去试。
    # 真正的拦截在 tools/paths.py 和 safety.py，这句只是降低试错成本。
    if os.environ.get("OPENCLAW_SANDBOX_ROOT", "").strip():
        lines += [
            "**本任务只能访问当前工作目录内的文件。**",
            "`..`、指向工作区外的绝对路径、`_work/grader` 和同批次其他题的"
            "工作树都会被直接拒绝。临时文件放工作目录下的 `_scratch/`。",
            "",
        ]
    return "\n".join(lines)


def _platform_name() -> str:
    """人类可读的平台名。"""
    return {
        "win32": "Windows",
        "darwin": "macOS",
        "linux": "Linux",
    }.get(sys.platform, sys.platform)


_ENV = _detect_environment()

# 保留 PowerShell 路径用于运行时降级
_PS_EXE = _find_powershell() if sys.platform == "win32" else None


def get_bash_description() -> str:
    """生成注入环境信息的工具描述。

    这个描述会作为 tool definition 的 description 发送给 LLM，
    LLM 看到后就知道当前是什么 Shell、该用什么命令。
    """
    hints_text = "\n".join(f"    - {h}" for h in _ENV["hints"])
    safety_rules = (
        "\n"
        "Safety rules (commands matching these will be BLOCKED and return exit_code=-2):\n"
        "    - DO NOT use: rm -rf /, dd, mkfs, format, shutdown, chmod 777 on system paths\n"
        "    - DO NOT pipe curl/wget output to bash/sh/python (e.g. curl ... | bash)\n"
        "    - DO NOT use eval with dynamic content, base64 decode to pipes, or fork bombs\n"
        "    - For deleting files, prefer edit or write tools instead of rm when possible\n"
        "    - Use git safely: avoid push --force to main/master unless user explicitly requests it"
    )
    return (
        f"Execute a command in {_ENV['shell_name']}.\n"
        f"Output is truncated to {DEFAULT_MAX_LINES} lines or {DEFAULT_MAX_BYTES // 1024}KB.\n"
        f"Environment hints:\n{hints_text}"
        f"{safety_rules}"
    )


def get_env_info() -> dict:
    """返回当前环境信息（供外部查询）。"""
    return dict(_ENV)


# ---------------------------------------------------------------------------
# 安全审查集成
# ---------------------------------------------------------------------------

def _check_command_safety(command: str, work_dir: Path) -> dict:
    """调用安全审查引擎检查命令。

    Returns:
        {"blocked": bool, "message": str}
        blocked=True 时命令被阻断，message 是原因说明。
    """
    # 断网闸口放在最前面：它不是「这条命令危不危险」，而是「评测允许不允许」。
    # 放到 safety 之后会被 CAUTION/DANGEROUS 的解释掩盖，模型看到的原因是错的。
    try:
        from tools.execution.offline import network_attempt, BLOCK_MESSAGE
        reason = network_attempt(command)
    except ImportError:          # offline 模块缺失时按「不断网」处理
        reason = None
    if reason:
        return {"blocked": True, "message": f"[已断网] {reason}。\n{BLOCK_MESSAGE}"}

    try:
        from tools.builtins.safety import analyze, RiskLevel
        result = analyze(command, str(work_dir))
        msg = result.to_message()

        # BLOCKED：永久禁止，问谁都不行
        if result.blocked:
            return {"blocked": True, "message": msg}

        # DANGEROUS：**以前这里只阻断、不问人** —— LLM 收到「需要确认」
        # 却无从确认，只能换别的写法硬绕（实测 5254 的 `cd && curl` 就这样
        # 白烧一步）。现在真的去问：确认了就放行，拒绝了才阻断。
        if result.needs_confirm:
            if _confirm_dangerous(command, result.reasons):
                print("  [Safety] 用户已确认，放行该命令。")
                return {"blocked": False, "message": ""}
            return {
                "blocked": True,
                "message": (
                    msg + "\n  [已拒绝] 用户未批准执行该命令，请改用更安全的写法"
                    "（路径留在工作目录内、避免管道到解释器、把破坏性操作拆成可验证的小步）。"
                ),
            }

        # CAUTION 级放行但加备注
        if result.risk_level == RiskLevel.CAUTION:
            print(f"  [Safety] {result.risk_level.value.upper()}: {'; '.join(result.reasons[:2])}")
            # safety 判的是「这条命令危不危险」；git 改写类命令是另一个问题：
            # 「跑完之后还能不能相信仓库里的代码」。`git reset --hard` 不是
            # 危险命令，但它会静默丢掉尚未验证的工作区改动。这一类交给人确认。
            git_check = _confirm_git_rewrite(command, work_dir)
            if git_check["blocked"]:
                return git_check
        return {"blocked": False, "message": ""}
    except ImportError:
        # safety 模块不可用时，放行一切命令（保守降级）
        return {"blocked": False, "message": ""}


def _confirm_git_rewrite(command: str, work_dir: Path) -> dict:
    """git 改写类命令的确认闸口（延迟 import，避免 tools → tools 循环依赖）。

    返回 {"blocked": bool, "message": str}，与 _check_command_safety 约定一致。
    verify 模块不可用时放行 —— 这只是二次提醒，不该成为新的故障点。
    """
    try:
        from tools.verification.verify import confirm_git_command
    except ImportError:
        return {"blocked": False, "message": ""}
    return confirm_git_command(command, str(work_dir))


# 评测沙盒的自动确认开关。只在 evals/run_eval.py 里设置，产品默认关闭。
_AUTO_CONFIRM_ENV = "OPENCLAW_SAFETY_AUTO_CONFIRM"
_TRUTHY = {"1", "true", "yes", "on"}


def _safety_auto_confirm() -> bool:
    return os.environ.get(_AUTO_CONFIRM_ENV, "").strip().lower() in _TRUTHY


def _confirm_dangerous(command: str, reasons: list[str]) -> bool:
    """向用户确认一条 DANGEROUS 命令。

    **拿不到用户答复时返回 False（拒绝）** —— 这是有意的保守选择：
    无人值守时宁可让 agent 换个安全写法，也不默认放行破坏性命令。
    （同类场景请对比 checkpoint 的处理：那里"状态未知"时也是不重跑。）

    **评测专用豁免**：环境变量 OPENCLAW_SAFETY_AUTO_CONFIRM 为真时直接放行。
    这是给 evals/run_eval.py 用的 —— 评测沙盒里没有真人可确认，被拒的命令
    会让 agent 反复换写法直至超时，污染的是「agent 能不能修 bug」这个结论。
    只放宽 DANGEROUS：BLOCKED 在 _check_command_safety() 里更早返回，进不来。
    产品默认不设置该变量，行为不变。

    用延迟 import 避免 tools → agent 的反向依赖；agent 不存在时按拒绝处理。
    """
    if _safety_auto_confirm():
        print(f"  [Safety] {_AUTO_CONFIRM_ENV}=1（评测模式）→ 自动确认放行。")
        return True
    try:
        from agent.confirm import get_confirmer
    except ImportError:
        return False
    res = get_confirmer().confirm_safety(command, "；".join(reasons[:3]))
    if res.decision == "unavailable":
        print("  [Safety] 非交互环境，无法确认 —— 按拒绝处理。")
    return res.approved


# ---------------------------------------------------------------------------
# 命令执行
# ---------------------------------------------------------------------------

def _exec(cmd_args: list[str] | str, use_shell: bool,
          work_dir: Path, timeout: int | None) -> subprocess.CompletedProcess:
    """单次执行命令，统一编码和错误处理。"""
    # 离线评测：命令闸口只拦得住「看得出来的」出网命令，这里是兜底 ——
    # 万一模型用了没覆盖到的客户端（换了拼写、脚本里藏一层），
    # 死代理会让它一样连不出去，而且连接被立即拒绝、不会卡住等超时。
    try:
        from tools.execution.offline import blackhole_env
        net_env = blackhole_env()
    except ImportError:
        net_env = {}

    return subprocess.run(
        cmd_args,
        shell=use_shell,
        cwd=work_dir,
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8", **net_env},
    )


def _build_result(result: subprocess.CompletedProcess,
                  command: str = "") -> dict:
    """把 subprocess 结果转成统一字典，含截断逻辑。"""
    output = result.stdout or ""
    if result.stderr:
        separator = "\n" if output else ""
        output += f"{separator}{result.stderr}"

    # ⚠️ /tmp 检测 —— **即时反馈**，比 system prompt 里隔几十轮的叮嘱有效。
    # 实测 2026-09-14：agent 在 bash 里用 /tmp 后确实"能用"（Git Bash 会映射到
    # 系统临时目录），于是它建立了「/tmp 可用」的信心，直到 read 报 File not found
    # 才发现不对。9646 那次连着 14 次碰 /tmp，其中 2 次跨工具读取失败。
    #
    # 在**它刚写完的那一刻**告诉它，而不是等它撞墙 —— 这是本条的价值所在。
    if command and _uses_tmp(command):
        output += _TMP_HINT

    # 截断行数
    lines = output.split("\n")
    if len(lines) > DEFAULT_MAX_LINES:
        lines = lines[-DEFAULT_MAX_LINES:]
        output = "\n".join(lines)
        output = f"[Output truncated to last {DEFAULT_MAX_LINES} lines]\n{output}"

    # 截断字节数
    if len(output.encode("utf-8")) > DEFAULT_MAX_BYTES:
        output_bytes = output.encode("utf-8")
        output = output_bytes[-DEFAULT_MAX_BYTES:].decode("utf-8", errors="ignore")
        output = f"[Output truncated to last {DEFAULT_MAX_BYTES // 1024}KB]\n{output}"

    return {
        "stdout": output,
        "stderr": result.stderr or "",
        "exit_code": result.returncode,
    }


# /tmp 的痕迹：只认"看起来像路径"的用法，避免把 grep "/tmp" 这类也报出来。
# 判据是 /tmp 后面跟 / 、空白、引号或行尾 —— 即它确实在被当路径用。
_TMP_PATH_RX = re.compile(r"""/tmp(?=[/\s"'\\]|$)""")

# 提示语。要点：说清**现象**（能用但读不到）+ **替代**（_scratch/）——
# 只说"别用"实测无效（6 → 15 次）。
_TMP_HINT = (
    "\n\n[提示] 检测到命令里用了 /tmp。\n"
    "  · 在 bash 里它能用（Git Bash 映射到系统临时目录），**但其他工具看不到它**：\n"
    "    你用 bash 写进 /tmp/x 的文件，read/write/edit 会当成另一个位置，"
    "读不到（报 File not found）。\n"
    "  · 请改用工作目录下的 `_scratch/`，例如：\n"
    "      pip download pytest -d _scratch/pt\n"
    "      read _scratch/pt/x/_pytest/nodes.py\n"
    "  · `_scratch/` 已被所有工具一致识别，是唯一安全的选择。"
)


def _uses_tmp(command: str) -> bool:
    """命令里是否把 /tmp 当路径用（不是当搜索字符串）。"""
    return bool(_TMP_PATH_RX.search(command))


def bash(command: str, timeout: int | None = None, cwd: str | None = None,
         force: bool = False) -> dict:
    """执行命令（自动适配当前 shell 环境 + 安全审查）。

    Args:
        command: 要执行的命令
        timeout: 超时时间（秒）。None 用 DEFAULT_TIMEOUT（300s），不会无限等
        cwd: 工作目录，None 表示当前目录
        force: 设为 True 可跳过安全审查（仅限已确认的危险命令）

    Returns:
        {"stdout": str, "stderr": str, "exit_code": int}
        超时或异常时 exit_code 为 -1
        被安全审查拦截时 exit_code 为 -2、is_error 为 True，stderr 含拦截原因

    如果当前 shell 是 Git Bash 但执行后发现 WSL 桩错误，
    自动降级到 PowerShell 重试一次。
    """
    if cwd:
        work_dir = Path(cwd)
    else:
        work_dir = Path.cwd()

    if not work_dir.exists():
        raise FileNotFoundError(f"Working directory does not exist: {work_dir}")

    # 没传就落到默认预算，绝不无限期等待（见 DEFAULT_TIMEOUT 的说明）。
    # 模型偶尔把秒数写成字符串（"600"）：能转就用，转不了按「没传」处理；
    # 显式传 0 / 负数同理。
    try:
        timeout = int(timeout) if timeout is not None else None
    except (TypeError, ValueError):
        timeout = None
    if not timeout or timeout <= 0:
        timeout = DEFAULT_TIMEOUT

    # ---- 安全审查 ----
    if not force:
        safety_result = _check_command_safety(command, work_dir)
        if safety_result["blocked"]:
            # is_error=True 会被 ToolExecutor 识别，计入 tool_errors。
            # 以前只有 exit_code=-2 而 is_error=False，命令根本没跑却算成功，
            # tool_error_rate 恒为 0 —— 拦截对评测指标完全不可见。
            return {
                "stdout": "",
                "stderr": safety_result["message"],
                "exit_code": -2,
                "is_error": True,
            }

    try:
        result = _do_exec(command, timeout, work_dir)
        return _build_result(result, command)
    except subprocess.TimeoutExpired:
        return {
            "stdout": "",
            "stderr": (f"Command timed out after {timeout} seconds. "
                       "Its effects are unknown. Inspect the workspace before retrying."),
            "exit_code": -1,
            "timed_out": True,
            "side_effect_unknown": True,
            "is_error": True,
        }
    except Exception as e:
        return {
            "stdout": "",
            "stderr": str(e),
            "exit_code": -1,
        }


def _do_exec(command: str, timeout: int | None,
             work_dir: Path) -> subprocess.CompletedProcess:
    """执行命令，必要时降级到 PowerShell。"""
    shell_cmd = _ENV.get("shell_cmd")
    if shell_cmd is not None:
        cmd_args = [*shell_cmd, command]
        use_shell = False
    else:
        cmd_args = command
        use_shell = True

    result = _exec(cmd_args, use_shell, work_dir, timeout)

    # 运行时降级：Git Bash 输出里混入了 WSL 桩错误 → 切 PowerShell 重试
    if _is_wsl_error(result) and _PS_EXE is not None:
        ps_cmd = [_PS_EXE, "-NoProfile", "-NonInteractive", "-Command", command]
        result = _exec(ps_cmd, False, work_dir, timeout)

    return result


def _is_wsl_error(result: subprocess.CompletedProcess) -> bool:
    """判断命令是否因 WSL 桩导致失败。"""
    output = (result.stdout + result.stderr).upper()
    return _WSL_ERROR_MARKER in output and result.returncode != 0


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print(f"Detected environment: {_ENV['shell_name']}")
    print(f"Shell cmd: {_ENV['shell_cmd']}")
    print(f"PS fallback : {_PS_EXE}")
    print()
    print(f"Tool description preview:\n{get_bash_description()[:600]}")
    print()
    if len(sys.argv) > 1:
        try:
            result = bash(" ".join(sys.argv[1:]))
            print(result["stdout"])
            if result["stderr"]:
                print(result["stderr"], file=sys.stderr)
            sys.exit(result["exit_code"])
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        # 无参数时跑诊断
        print("--- Quick diagnostic ---")
        r = bash("ls tools/builtins/")
        print(f"exit={r['exit_code']}, stdout={r['stdout'][:100]!r}")
