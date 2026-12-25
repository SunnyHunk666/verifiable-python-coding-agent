"""生成任务的判分器必须「不可能被提交的代码弄崩」。

## 这不是理论问题

2026-10-30 基线重跑里，8950 的 agent 改的是 `skip()` 这类函数。判分器
`exec(assertions)` 时 pytest 的 `Skipped` 被抛出来 —— 它继承的是
**BaseException**，而原实现只抓 `(SystemExit, Exception)`，于是异常穿出判分器、
穿出 `task_worker`，进程 exit=1：

    报告上：outcome=error、tool_calls=0、tokens=0
    实际：  agent 跑了 30 步、478 秒

一次判分失败把整条过程指标一起带走了。更根本的问题是：**判分器是尺子**，
尺子不该因为被量的东西动了就崩掉。给不出结论时结论就是「不通过」，但
理由必须写清楚是什么异常。

这组测试同时锁住两层：判分器自己抓 BaseException，以及 worker 侧
（`_grade_safely`）判分崩了也不丢指标。
"""

from __future__ import annotations

from pathlib import Path

from evals.generated_loader import _make_grade
from evals.task_worker import _grade_safely


def _sandbox(tmp_path: Path, src: str) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "mod.py").write_text(src, encoding="utf-8")
    return tmp_path


# ---------------------------------------------------------------------------
# 判分器自己
# ---------------------------------------------------------------------------

def test_assertion_raising_a_base_exception_subclass_is_a_failure(tmp_path):
    """复现 8950：assertions 里抛出的不是 Exception，而是 BaseException。"""
    d = _sandbox(tmp_path, "class Skipped(BaseException):\n    pass\n")
    passed, reason = _make_grade("mod.py", "raise Skipped('x')")(d, "")
    assert passed is False
    assert "Skipped" in reason


def test_submitted_file_that_exits_at_import_is_a_failure(tmp_path):
    """agent 的文件在模块级就 SystemExit —— 也必须给出结论。"""
    d = _sandbox(tmp_path, "raise SystemExit(3)\n")
    passed, reason = _make_grade("mod.py", "assert True")(d, "")
    assert passed is False
    assert "无法执行" in reason


def test_base_exception_from_assertions_is_labelled_with_its_type(tmp_path):
    """结论是 False，但理由里要能看出这是「异常」而不是「断言不成立」。"""
    d = _sandbox(tmp_path, "x = 1\n")
    passed, reason = _make_grade("mod.py", "raise SystemExit('bye')")(d, "")
    assert passed is False
    assert "SystemExit" in reason


def test_normal_pass_and_fail_are_unchanged(tmp_path):
    d = _sandbox(tmp_path, "value = 1\n")
    assert _make_grade("mod.py", "assert value == 1")(d, "")[0] is True

    passed, reason = _make_grade("mod.py", "assert value == 2")(d, "")
    assert passed is False
    assert "断言失败" in reason


def test_missing_file_is_reported(tmp_path):
    passed, reason = _make_grade("nope.py", "assert True")(tmp_path, "")
    assert passed is False
    assert "不存在" in reason


# ---------------------------------------------------------------------------
# worker 侧：判分崩了也不能丢指标
# ---------------------------------------------------------------------------

class _PytestSkipped(BaseException):
    """与 pytest 的 Skipped 同构：继承 BaseException，不是 Exception。"""


class _Task:
    def __init__(self, exc):
        self._exc = exc

    def grade(self, _d, _out):
        raise self._exc


def test_grade_crash_returns_a_failure_instead_of_killing_the_worker(tmp_path):
    passed, reason = _grade_safely(_Task(_PytestSkipped("x")), tmp_path, "")
    assert passed is False
    assert "_PytestSkipped" in reason


def test_grade_crash_message_keeps_the_exception_text(tmp_path):
    passed, reason = _grade_safely(_Task(RuntimeError("boom")), tmp_path, "")
    assert passed is False and "boom" in reason


def test_normal_grade_passes_through_untouched(tmp_path):
    class _Ok:
        def grade(self, _d, _out):
            return True, "全部断言通过"

    assert _grade_safely(_Ok(), tmp_path, "") == (True, "全部断言通过")
