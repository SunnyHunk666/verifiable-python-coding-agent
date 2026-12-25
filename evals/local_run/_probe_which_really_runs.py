"""验证：bash 工具真正执行的是哪一份可执行文件？

背景问题（用户提的）：
    「我的 bash 设计了 git bash 来跨平台，那真正调用时，
      执行的是 git 的，还是当前操作系统的？」

答案要落到**具体文件路径**上，不能只凭印象说「用了 Git Bash」。
本脚本连续追问 4 层：
    1. 框架选中的 shell 是哪个文件？（bash.py 的检测结果）
    2. 通过这个 shell 跑 `which find`，拿到的是谁？
    3. 不用框架、直接自己 subprocess 调 bash，拿到的又是谁？（对照）
    4. 同一个 find 在两种 shell 下的行为差异实测

结论指向：**不是二选一，而是两个不同层次的东西叠加**。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PROJECT_ROOT = _HERE.parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

W = 72


def _hr(t: str) -> None:
    print()
    print("=" * W)
    print(f"  {t}")
    print("=" * W)


def probe_framework_choice() -> None:
    """第 1 层：框架自己选中的 shell 文件是谁。"""
    _hr("1. 框架选中的 shell（tools/builtins/bash.py 检测结果）")
    from tools.builtins.bash import get_env_info
    env = get_env_info()
    print(f"    shell_name : {env['shell_name']}")
    print(f"    shell_cmd  : {env['shell_cmd']}")
    print(f"    use_shell  : {env['use_shell']}")
    print()
    print("    ↑ 注意：这不是 'bash' 三个字母，是一个**绝对路径的 exe**。")


def probe_which_inside_framework() -> None:
    """第 2 层：在框架选中的 shell 里，find 解析到谁。"""
    _hr("2. 框架的 shell 里，`find` 解析到谁")
    from tools.builtins.bash import bash
    r = bash('which -a find; echo "---"; which -a ls; echo "---"; which -a python')
    print(r["stdout"])


def probe_direct_subprocess() -> None:
    """第 3 层：绕开框架，直接 subprocess 调 bash —— 对照。"""
    _hr("3. 对照组：绕开框架直接调 bash.exe")
    from tools.builtins.bash import _ENV
    exe = _ENV["shell_cmd"][0]
    r = subprocess.run([exe, "-c", "which find; echo PATH=$PATH | tr ':' '\\n' | head -5"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=10)
    print(f"    exe     : {exe}")
    print(f"    stdout  :\n{r.stdout}")
    print("    ↑ 和上面一致 → 说明「用哪个 shell」是框架**显式指定 exe**，"
          "不是靠 PATH 撞运气。")


def probe_native_alternative() -> None:
    """第 4 层：如果不用 Git Bash，Windows 原生会执行什么。"""
    _hr("4. 如果那一步换成 PowerShell / cmd，find 又是什么")
    ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"

    r1 = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command",
                         "(Get-Command find -ErrorAction SilentlyContinue).Source"],
                        capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=15)
    print(f"    PowerShell 里 Get-Command find -> {r1.stdout.strip() or '(空)'}")

    r2 = subprocess.run(["where", "find"], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=15)
    print(f"    cmd 里 where find ->\n        " +
          r2.stdout.strip().replace("\n", "\n        "))

    print()
    print("    ↑ 同一个单词 `find`，在不同 shell 里指向**不同程序、语义完全不同**：")
    print("        Git Bash 的 find  -> 按**文件名**找（findutils）")
    print("        Windows 的 find   -> 按**文件内容**找（等于 grep）")


def probe_semantics_diff() -> None:
    """第 5 层：语义差异实测 —— 同一个命令两种结果。"""
    _hr("5. 实测语义差异：`find <目录> -name X` vs `find \"X\" <文件>`")
    from tools.builtins.bash import _ENV
    exe = _ENV["shell_cmd"][0]

    # Git Bash 语义
    r1 = subprocess.run(
        [exe, "-c", 'find tools/builtins -name "bash.py"'],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=20, cwd=str(_PROJECT_ROOT))
    print(f"    [Git Bash] find tools/builtins -name \"bash.py\"")
    print(f"        -> {r1.stdout.strip() or '(无输出)'}")

    # Windows 原生 find 语义（只找内容里含 bash.py 的行）
    r2 = subprocess.run(["find", "bash.py", "tools\\builtins\\bash.py"],
                        capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=20, cwd=str(_PROJECT_ROOT))
    print(f"    [Windows ] find \"bash.py\" tools\\builtins\\bash.py")
    print(f"        -> {(r2.stdout.strip() or '(无输出)')[:120]}")

    print()
    print("    ↑ 同一台机器、同一个词 find，参数顺序和含义完全相反。")
    print("      这就是「跨平台自适应」真正要解决的问题。")


def probe_tool_layer() -> None:
    """第 6 层：另一条完全不同的路径 —— find 工具（不经过 shell）。"""
    _hr("6. 别混淆：框架自己的 find **工具**走的是另一条路")
    import inspect
    import importlib
    # ⚠️ 踩过：`from tools.builtins import find` 拿到的是**函数**（__init__.py
    #    把它导出成了工具），不是模块。要用 importlib 按模块名取。
    find_mod = importlib.import_module("tools.builtins.find")
    src = inspect.getsource(find_mod.find)
    uses_fd = "fd" in src
    uses_bash = "bash" in src
    print(f"    tools/builtins/find.py 里出现 'fd'   : {uses_fd}")
    print(f"    tools/builtins/find.py 里出现 'bash' : {uses_bash}")
    print()
    print("    它直接 subprocess 调 `fd`（fallback 是 Python glob），")
    print("    **完全不经过 shell** —— 不继承 PATH、不继承 Git Bash 语义。")
    print("    所以 find 工具和「bash 里写 find」是两套东西。")


def main() -> int:
    print()
    print("#" * W)
    print("#  bash 工具执行的到底是 Git 的，还是操作系统的？")
    print("#" * W)
    probe_framework_choice()
    probe_which_inside_framework()
    probe_direct_subprocess()
    probe_native_alternative()
    probe_semantics_diff()
    probe_tool_layer()
    _hr("总结")
    print("""
    不是「二选一」。真实现状是三层叠加：

    ① **框架显式指定了一个 exe** → D:\\gitHub\\Git\\usr\\bin\\bash.exe
       这一步是「用 Git 的」，而且写死在 shell_cmd 里，不靠 PATH。

    ② **但这个 exe 打开的进程，仍然是 Windows 进程**，
       跑的是 Windows 内核、Windows 文件系统、Windows 的路径规则。

    ③ **进了这个 shell 之后，命令走 git 自带的 PATH**
       → find/ls/grep 全部优先命中 Git 目录下的 GNU 版本，
         **排在 C:\\Windows\\System32 前面**。

    所以准确的说法是：
    「**执行入口是 Git Bash（一个 Windows 程序），
      它把命令路由到了 Git 自带的 Unix 工具链上**」。

    评审里别说「跑在 Linux 里」——那是错的（不是 Linux，没有内核），
    别说「就是 Windows 命令」——那也是错的（find 不是 Windows 的 find）。
    """)
    return 0


if __name__ == "__main__":
    sys.exit(main())
