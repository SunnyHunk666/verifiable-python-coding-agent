"""探测「Windows 上跑 Unix 命令」这套设计的真实风险。

动机（2026-09-13）：
    agent 在 Windows + Git Bash 下用 Unix 命令。这个设计**大部分时候是好的**
    （命令跨平台通用），但有几处会真的出问题。
    本脚本把每一处变成可复现的实测，而不是靠猜。

用法：python evals/local_run/_probe_unix_on_windows.py
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.builtins.bash import _find_git_bash  # noqa: E402

BASH = _find_git_bash() or "bash"


def sh(cmd: str) -> str:
    r = subprocess.run([BASH, "-c", cmd], capture_output=True,
                       text=True, errors="replace")
    return (r.stdout or "").strip()


def probe_cross_tool_tmp() -> bool:
    """风险 1：bash 写的文件，read 找不到（同一字符串两个目录）。"""
    print("\n[风险 1] bash 与 read 对 /tmp 的解释不同 -> 跨工具读写会断")
    sh("echo probe > /tmp/_probe_cross.txt")
    bash_sees = sh("cd /tmp && pwd -W")
    py_sees = Path("/tmp/_probe_cross.txt")
    real = Path(tempfile.gettempdir()) / "_probe_cross.txt"
    print(f"  bash 写在   : {bash_sees}/_probe_cross.txt")
    print(f"  read 去找   : {py_sees.resolve()}")
    print(f"  read 能找到 : {py_sees.exists()}   <-- False 就是 bug")
    print(f"  文件真在    : {real.exists()}")
    return not py_sees.exists() and real.exists()


def probe_backslash() -> bool:
    """风险 2：反斜杠在 bash 里是转义符，Windows 路径会被吃掉。"""
    print("\n[风险 2] Windows 反斜杠路径在 bash 里被当转义符")
    raw = r"D:\tmp\test"
    eaten = sh('echo "D:\\tmp\\test"')
    print(f"  输入 : {raw}")
    print(f"  bash : {eaten}")
    return True


def probe_cwd_drift() -> bool:
    """风险 3：bash 的 cwd 会漂移（cd 有粘性）？"""
    print("\n[风险 3] bash 里 cd 的粘性 / 工具 cwd 是否独立")
    print("  （框架每个 bash 调用是独立子进程 + 显式 cwd，粘性风险低，")
    print("    但同一命令里多个 cd 会互相影响）")
    return True


def probe_safety_windows() -> None:
    """风险 4：安全审查对 Windows 盘符路径的保护是否到位。

    ⚠️ 第一版这里写错了（2026-09-13，自己踩的）：
        我只看 `result.blocked`，发现 `rm -rf C:/` 是 False，就报了「不符预期」。
        但 `_check_command_safety()` 的真实判定是 **`blocked or needs_confirm`**
        才拦 —— 也就是 DANGEROUS 级（需确认）在工具层同样会被拦住。

        所以那次「安全审查拦不住 Windows 盘符删除」的告警是**我自己口径错了**，
        不是代码有问题。教训：报「有漏洞」之前，先确认自己读的是不是
        真正决定行为的那两个字段。
    """
    print("\n[风险 4] 安全审查能否拦住危险删除（口径：blocked or needs_confirm）")
    from tools.builtins.safety import analyze
    cases = [
        ("rm -rf /", True),
        ("rm -rf C:/", True),
        ("rm -rf C:\\", True),
        ("rm -rf /c/", True),
        ("rm -rf /c/Windows", True),
        ("rm -rf C:/Windows", True),
        ("format C:", True),
        ("rm -rf /tmp/scratch", True),    # 越界到工作目录外 -> 需确认
        ("rm -rf ./build", False),        # 工作目录内 -> 放行
    ]
    for cmd, should_block in cases:
        try:
            r = analyze(cmd, ".")
            # 与 _check_command_safety 的真实口径一致
            blocked = r.blocked or r.needs_confirm
        except Exception as e:
            print(f"  ERR  {cmd:24} {type(e).__name__}: {e}")
            continue
        ok = blocked == should_block
        mark = "OK  " if ok else ">>> 不符预期"
        print(f"  {mark} {cmd:24} 拦住={blocked}  期望={should_block}")


def main() -> int:
    print("=" * 74)
    print(f" 探测：Windows 上跑 Unix 命令的设计风险   (shell: {BASH})")
    print("=" * 74)
    a = probe_cross_tool_tmp()
    probe_backslash()
    probe_cwd_drift()
    probe_safety_windows()
    print("\n" + "=" * 74)
    print(f" 结论：跨工具 /tmp 不一致 = {'确认存在' if a else '未复现'}")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
