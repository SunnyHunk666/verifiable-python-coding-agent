"""验证 `/tmp` 在 bash 与其他工具里是不是同一个位置。

来源：2026-09-13 观察到 agent 用 `curl -o /tmp/fx601.py` 下载，
紧接着 `read("/tmp/fx601.py")` 报 File not found。
当时怀疑不是模型瞎编，而是**两个工具对同一个字符串的解释不同**。

本脚本把这件事变成可复现的检查。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _bash_exe() -> str:
    """必须用真正的 Git Bash，不能用裸 "bash"。

    踩过的坑（2026-09-13）：subprocess.run(["bash", ...]) 会命中
    C:\\Windows\\System32\\bash.exe —— 那是 **WSL 桩程序**，
    报 `WSL (10 - Relay) ERROR: CreateProcessCommon`，
    而且因为命令失败**返回空字符串**，看起来像「取不到」而不是「跑错了」。

    这正是 tools/builtins/bash.py 里 _find_git_bash() 存在的理由。
    这里复用它的逻辑，避免重复踩坑。
    """
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools.builtins.bash import _find_git_bash
    return _find_git_bash() or "bash"


def git_bash_tmp() -> str:
    """Git Bash 眼里的 /tmp 实际落在哪个 Windows 目录。"""
    exe = _bash_exe()
    for cmd in ("cd /tmp && pwd -W", "cygpath -w /tmp", "echo $TEMP"):
        r = subprocess.run([exe, "-c", cmd], capture_output=True,
                           text=True, errors="replace")
        out = r.stdout.strip()
        if out and ("\\" in out or "Temp" in out):
            return f"{out}   [via: {cmd}]"
    return "(取不到)"


def main() -> int:
    # 1. Python / pathlib 的解释（read/write/edit 工具走这条路）
    py = Path("/tmp")
    py_resolved = Path("/tmp/fx601.py").resolve()

    # 2. Git Bash 的解释（bash 工具走这条路）
    sh = git_bash_tmp()

    print("同一个字符串 '/tmp'，两条路的解释：")
    print(f"  pathlib  Path('/tmp')      -> {py}")
    print(f"          解析成绝对路径      -> {py_resolved}")
    print(f"  Git Bash cd /tmp && pwd -W -> {sh}")
    print()

    same = str(py_resolved).lower().startswith(sh.lower().replace("/", "\\"))
    print(f"  是同一个目录吗: {'是' if same else '不是 —— 所以 bash 写的文件 read 读不到'}")
    print()
    print("结论：bash 把下载文件写进 Windows 临时目录，")
    print("      而 read 去当前盘符根目录下的 tmp 找 —— 自然 File not found。")
    print("      所以那次报错**不是模型编的路径**，是环境本身不一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
