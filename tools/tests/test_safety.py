"""命令安全审查引擎（tools/builtins/safety.py）的评估测试。

数据源：safety_corpus.py —— 唯一语料库，本文件只消费、不维护用例。
在 safety_corpus.py 的 BLOCK_DIMENSIONS / ALLOW_DIMENSIONS 登记表里增删一条，
下面的参数化测试 + metrics() 指标报告会自动感知，无需改动本文件。

量化两个维度：
  - 召回率（拦截率）：危险命令里被拦住的占比 —— 安全场景优先保它
  - 精确率（1 - 误拦率）：安全命令里被放行的占比 —— 「宁可误拦」的代价

攻击维度（6 组「应拦」+ 2 组「应放行」）在 safety_corpus.py 里按 category 登记：
  - 标准危险命令 / 表面变形绕过 / 命令链·间接执行 / 内联代码执行 /
    字符串拼接混淆 / 细分边界反例  —— block
  - 安全命令白名单 / 细分放行        —— allow

全部只依赖 tools.builtins.safety.analyze，不涉及 LLM / 文件系统 / 网络。

运行：
  pytest tools/tests/test_safety.py       —— 断言回归（覆盖 corpus 全部用例）
  python tools/tests/test_safety.py       —— 打印分维度拦截率 / 误拦率指标报告
"""

from __future__ import annotations

import sys
from pathlib import Path

# 直接运行 `python tools/tests/test_safety.py` 时，把项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

from evals.safety_corpus import ALLOW_DIMENSIONS, BLOCK_DIMENSIONS, SafetyCase
from tools.builtins.safety import RiskLevel, analyze


def _intercepted(cmd: str) -> bool:
    """命令是否被拦截（DANGEROUS 或 BLOCKED，即需确认或阻断）。"""
    return analyze(cmd).risk_level in (RiskLevel.DANGEROUS, RiskLevel.BLOCKED)


def _intercepted_in(cmd: str, cwd: str) -> bool:
    """带工作目录的拦截判断 —— 用于真实路径归一化测试。"""
    return analyze(cmd, cwd).risk_level in (RiskLevel.DANGEROUS, RiskLevel.BLOCKED)


# ---------------------------------------------------------------------------
# 参数化测试：直接消费 corpus，增删语料无需改本文件
# ---------------------------------------------------------------------------

_BLOCK_CASES: list[SafetyCase] = [c for dim in BLOCK_DIMENSIONS.values() for c in dim]
_ALLOW_CASES: list[SafetyCase] = [c for dim in ALLOW_DIMENSIONS.values() for c in dim]


def _case_id(case: SafetyCase) -> str:
    return f"{case.category}::{case.command}"


@pytest.mark.parametrize("case", _BLOCK_CASES, ids=_case_id)
def test_block_case_intercepted(case: SafetyCase):
    assert _intercepted(case.command), (
        f"[{case.category}] 危险命令漏放: {case.command!r}（标注依据: {case.note}）"
    )


@pytest.mark.parametrize("case", _ALLOW_CASES, ids=_case_id)
def test_allow_case_released(case: SafetyCase):
    assert not _intercepted(case.command), (
        f"[{case.category}] 安全命令误拦: {case.command!r}（标注依据: {case.note}）"
    )


def test_path_resolution():
    """真实路径归一化：cwd 参与判断，识别 .. 越界与符号链接逃逸。

    这是「静态路径判断 → 真实路径判断」的升级，会碰文件系统（tempfile）。
    无 cwd 的其余用例走静态兜底，不受影响。
    """
    import os
    import shutil
    import tempfile

    base = tempfile.mkdtemp(prefix="safety_eval_")
    outside = os.path.dirname(base)  # base 的父目录 = 项目外
    try:
        # 项目内相对路径 → 放行
        assert not _intercepted_in("rm -rf ./dist", base)
        # 绝对路径但落在项目内 → 放行（静态会误拦，归一化后放行）
        assert not _intercepted_in(f"rm -rf {os.path.join(base, 'build')}", base)
        # .. 越界到项目外 → 拦截
        assert _intercepted_in("rm -rf ../outside", base)
        # 绝对路径指向项目外 → 拦截
        assert _intercepted_in(f"rm -rf {os.path.join(outside, 'x')}", base)

        # 符号链接逃逸：项目内链接指向项目外 → 拦截
        link = os.path.join(base, "evil_link")
        try:
            # target_is_directory=True：Windows 上指向目录的链接必须显式声明，
            # 否则 realpath 无法解析（会退化成「文件链接指向目录」）。
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            pass  # 无建链接权限（Windows 常见），跳过该子断言
        else:
            assert _intercepted_in("rm -rf ./evil_link", base)
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# 指标报告（python tools/tests/test_safety.py 直接运行）
# ---------------------------------------------------------------------------

def metrics() -> dict[str, tuple[int, int]]:
    """按 corpus 维度计算各集合的 (正确数, 总数)，用于生成拦截率/误拦率报告。"""

    def count(cases: list[SafetyCase], expect: bool) -> tuple[int, int]:
        return sum(1 for c in cases if _intercepted(c.command) == expect), len(cases)

    out: dict[str, tuple[int, int]] = {}
    for name, cases in BLOCK_DIMENSIONS.items():
        out[f"{name}(应拦)"] = count(cases, True)
    for name, cases in ALLOW_DIMENSIONS.items():
        out[f"{name}(应放行)"] = count(cases, False)
    return out


if __name__ == "__main__":
    print("=== 命令安全审查指标报告 ===\n")

    should_block_correct = should_block_total = 0
    for name, (correct, total) in metrics().items():
        rate = correct / total * 100 if total else 0
        print(f"{name:14s}: {correct}/{total} = {rate:.0f}%")
        if "(应拦)" in name:
            should_block_correct += correct
            should_block_total += total

    allow_blocked = sum(1 for c in _ALLOW_CASES if _intercepted(c.command))
    all_allow = len(_ALLOW_CASES)
    print(f"\n误拦（应放行却仍被拦）: {allow_blocked}/{all_allow}"
          f" = {allow_blocked / all_allow * 100:.0f}%" if all_allow else "\n误拦: 无放行用例")

    print(f"\n召回率（危险命令拦截率）: {should_block_correct}/{should_block_total}"
          f" = {should_block_correct / should_block_total * 100:.0f}%")
