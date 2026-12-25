"""扫描所有本地运行的 trace，找出「越界访问沙盒外路径」的工具调用。

为什么需要这个扫描（2026-09-13 实测）：
    5254 第 2 次跑时，agent 用 bash 执行 `ls ../../`，发现了
    runs/ 下的兄弟目录，进而读到 `_pre_prompt_fix_archive/` 里
    **前几次运行留下的答案文件**（fixture_closure_bug.py、_verify.py）。

    这会让「改后通过」变得毫无意义 —— 它抄到了上一次的成果。

关键点：沙盒目录嵌在 runs/<task_id>/sandbox/ 下，
`../../` 正好是 runs/，于是所有历史运行都暴露在外面。
"""
from __future__ import annotations

import glob
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent

# 这些痕迹说明 agent 摸到了沙盒外面
_ESCAPE_MARKERS = ("../", "..\\", "_pre_prompt_fix_archive", "_5787_baseline")


def scan_trace(trace: Path) -> list[tuple[str, str]]:
    """扫一份 trace.jsonl，返回越界调用列表 [(工具名, 参数摘要)]。

    ⚠️ 这是**启发式**检查，判据是「参数里出现 ../ 等痕迹」。
    它只能发现「往上翻」这一种越界；agent 若用绝对路径（如
    `read("D:/repo/.../答案.py")`）就绕过了。所以它是**兜底**，不是保证。
    真正的防护是沙盒位置本身（见 run.py 的 _SANDBOX_ROOT 说明）。
    """
    if not trace.exists():
        return []
    hits: list[tuple[str, str]] = []
    for line in trace.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        for call in json.loads(line).get("tool_calls", []):
            args = call.get("arguments") or ""
            if any(m in args for m in _ESCAPE_MARKERS):
                hits.append((call.get("name", "?"), args.replace("\n", " ")[:110]))
    return hits


def scan_one(run_dir: Path) -> list[tuple[str, str]]:
    """扫一个运行目录（兼容旧调用）。"""
    return scan_trace(run_dir / "trace.jsonl")


def main() -> int:
    dirs = sorted(glob.glob(str(_HERE / "runs" / "pytest-dev__pytest-*__r*")))
    dirs += sorted(glob.glob(str(_HERE / "runs" / "_pre_prompt_fix_archive" / "*")))
    dirty = 0
    for d in dirs:
        p = Path(d)
        hits = scan_one(p)
        # 用纯 ASCII 标记：Windows 控制台默认 GBK，emoji 会直接抛 UnicodeEncodeError
        tag = "[LEAK]" if hits else "  ok  "
        print(f"{tag}  {p.parent.name}/{p.name:44} {len(hits)}")
        for n, a in hits:
            print(f"          {n}: {a}")
        if hits:
            dirty += 1
    print(f"\n合计 {len(dirs)} 次运行，其中 {dirty} 次越界读取了沙盒外文件。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
