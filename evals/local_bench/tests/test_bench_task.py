"""local_bench/bench_task.py 的纯逻辑测试（不跑 agent、不跑 pytest）。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from local_bench.bench_task import (
    BenchTask,
    _subset,
    apply_agent_env,
    judge_agent,
    load_validation,
    restore_test_files,
    touched_test_files,
)
from local_bench.fetch import Workspace
from local_bench.runner import RunResult


def _res(nodes: dict[str, str | None], *, timed_out: bool = False) -> RunResult:
    return RunResult(
        expected=list(nodes),
        exit_code=0,
        matched=nodes,
        timed_out=timed_out,
    )


def _ws(repo: Path, grader: Path) -> Workspace:
    return Workspace(
        instance_id="demo__demo-1",
        repo="pytest-dev/pytest",
        version="7.2",
        repo_dir=repo,
        grader_dir=grader,
    )


# ---------------------------------------------------------------------------
# 判分口径
# ---------------------------------------------------------------------------

def test_judge_agent_pass_requires_f2p_and_no_regression():
    f2p = _res({"t.py::a": "PASSED"})
    p2p = _res({"t.py::b": "PASSED", "t.py::c": "SKIPPED"})
    ok, reason = judge_agent(f2p, p2p)
    assert ok is True
    assert "F2P 1 个全过" in reason


def test_judge_agent_rejects_unfixed_f2p():
    ok, reason = judge_agent(
        _res({"t.py::a": "FAILED"}), _res({"t.py::b": "PASSED"}))
    assert ok is False
    assert "未通过" in reason


def test_judge_agent_rejects_p2p_regression():
    ok, reason = judge_agent(
        _res({"t.py::a": "PASSED"}), _res({"t.py::b": "FAILED"}))
    assert ok is False
    assert "P2P 回归" in reason


def test_judge_agent_rejects_unmatched_f2p_node():
    ok, reason = judge_agent(
        _res({"t.py::a": None}), _res({}))
    assert ok is False
    assert "找不到" in reason


def test_judge_agent_allows_empty_p2p():
    ok, _ = judge_agent(_res({"t.py::a": "PASSED"}), _res({}))
    assert ok is True


def test_judge_agent_rejects_timeout():
    ok, reason = judge_agent(
        _res({"t.py::a": "PASSED"}, timed_out=True), _res({}))
    assert ok is False
    assert "超时" in reason


def test_subset_keeps_only_requested_nodes():
    combined = _res({"t.py::a": "PASSED", "t.py::b": "FAILED"})
    sub = _subset(combined, ["t.py::a"])
    assert sub.matched == {"t.py::a": "PASSED"}
    assert sub.expected == ["t.py::a"]


# ---------------------------------------------------------------------------
# 防作弊：测试文件恢复
# ---------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True, timeout=30,
    )


@pytest.fixture()
def repo(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    (d / "pkg").mkdir()
    (d / "pkg" / "test_mod.py").write_text("assert 'good'\n", encoding="utf-8")
    (d / "src.py").write_text("x = 1\n", encoding="utf-8")
    _git(d, "init", "-q")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "baseline")
    return d


def test_touched_test_files_detects_edit_and_new_file(repo, tmp_path):
    ws = _ws(repo, tmp_path / "grader")
    (repo / "pkg" / "test_mod.py").write_text("assert 'cheat'\n", encoding="utf-8")
    (repo / "pkg" / "test_new.py").write_text("assert 1\n", encoding="utf-8")
    (repo / "src.py").write_text("x = 2\n", encoding="utf-8")
    assert touched_test_files(
        ws, ["pkg/test_mod.py", "pkg/test_new.py"]) == [
            "pkg/test_mod.py", "pkg/test_new.py"]


def test_touched_test_files_sees_committed_edits(repo, tmp_path):
    """agent 提交了自己改动后，status 是干净的，但审计字段仍要报出来。"""
    from local_bench.bench_task import baseline_commit

    base = baseline_commit(repo)
    ws = _ws(repo, tmp_path / "grader")
    (repo / "pkg" / "test_mod.py").write_text("assert 'cheat'\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "agent commit")
    assert subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True, text=True).stdout == ""

    assert touched_test_files(ws, ["pkg/test_mod.py"], base) == ["pkg/test_mod.py"]


def test_restore_test_files_reverts_edit_and_removes_added(repo, tmp_path):
    ws = _ws(repo, tmp_path / "grader")
    (repo / "pkg" / "test_mod.py").write_text("assert 'cheat'\n", encoding="utf-8")
    (repo / "pkg" / "test_new.py").write_text("assert 1\n", encoding="utf-8")
    restore_test_files(ws, ["pkg/test_mod.py", "pkg/test_new.py"])
    assert (repo / "pkg" / "test_mod.py").read_text(encoding="utf-8") == "assert 'good'\n"
    assert not (repo / "pkg" / "test_new.py").exists()


def test_restore_test_files_uses_baseline_not_agent_commit(repo, tmp_path):
    """agent 自己 commit 之后，恢复仍要回到根提交。"""
    from local_bench.bench_task import baseline_commit

    base = baseline_commit(repo)
    (repo / "pkg" / "test_mod.py").write_text("assert 'cheat'\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "agent commit")
    ws = _ws(repo, tmp_path / "grader")
    restore_test_files(ws, ["pkg/test_mod.py"], baseline=base)
    assert (repo / "pkg" / "test_mod.py").read_text(encoding="utf-8") == "assert 'good'\n"


def test_reset_workspace_discards_agent_commit_and_untracked(repo, tmp_path):
    from local_bench.bench_task import baseline_commit, reset_workspace

    base = baseline_commit(repo)
    (repo / "src.py").write_text("x = 99\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "agent commit")
    (repo / "scratch.txt").write_text("tmp", encoding="utf-8")
    ws = _ws(repo, tmp_path / "grader")
    reset_workspace(ws, base)
    assert (repo / "src.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (repo / "scratch.txt").exists()
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, timeout=30,
    ).stdout.strip()
    assert head == base


def test_restore_does_not_touch_source_files(repo, tmp_path):
    ws = _ws(repo, tmp_path / "grader")
    (repo / "src.py").write_text("x = 99\n", encoding="utf-8")
    restore_test_files(ws, ["pkg/test_mod.py"])
    assert (repo / "src.py").read_text(encoding="utf-8") == "x = 99\n"


# ---------------------------------------------------------------------------
# 验证集合
# ---------------------------------------------------------------------------

def test_load_validation_only_keeps_ok(tmp_path):
    path = tmp_path / "validation.json"
    path.write_text(json.dumps({
        "tasks": [
            {"instance_id": "a", "status": "ok", "duration_s": 1.0},
            {"instance_id": "b", "status": "g1_not_discriminating"},
        ],
    }), encoding="utf-8")
    rows = load_validation(path)
    assert set(rows) == {"a"}
    assert rows["a"]["duration_s"] == 1.0


# ---------------------------------------------------------------------------
# 环境口径
# ---------------------------------------------------------------------------

def test_apply_agent_env_prefers_task_venv(repo, tmp_path, monkeypatch):
    python = tmp_path / "venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    task = BenchTask(
        id="a", goal="g", setup=lambda d: None, grade=lambda d, o: (True, ""),
        workspace=_ws(repo, tmp_path / "grader"), python=python,
    )
    monkeypatch.setenv("PATH", "BASE")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    # apply_agent_env 会直接写这个变量；先用 setenv 占位，teardown 才会
    # 把它还原成「不存在」。只靠 delenv 的话，若变量原本就有值，
    # teardown 会把旧值写回去，污染后面的测试。
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", "")
    apply_agent_env(task)
    assert os.environ["PATH"].startswith(str(python.parent.resolve()))
    assert os.environ["PATH"].endswith(os.pathsep + "BASE")
    # pytest 是 src 布局，包路径要指到 src
    assert os.environ["PYTHONPATH"] == str((repo / "src").resolve())


def test_apply_agent_env_sets_sandbox_root(repo, tmp_path, monkeypatch):
    """路径闸门靠这个变量判断边界；漏设就等于闸门没开。"""
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", "")
    task = BenchTask(
        id="a", goal="g", setup=lambda d: None, grade=lambda d, o: (True, ""),
        workspace=_ws(repo, tmp_path / "grader"),
        python=tmp_path / "python.exe",
    )
    apply_agent_env(task)
    assert os.environ["OPENCLAW_SANDBOX_ROOT"] == str(repo.resolve())


def test_cleanup_removes_isolated_copy_only(tmp_path):
    """独立副本跑完就删；canonical 工作树（_work）不归 cleanup 管。"""
    canonical = tmp_path / "_work" / "tasks" / "a" / "repo"
    canonical.mkdir(parents=True)
    (canonical / "keep.txt").write_text("canonical", encoding="utf-8")

    isolated_root = tmp_path / "sandboxes" / "run__a"
    repo_copy = isolated_root / "repo"
    repo_copy.mkdir(parents=True)
    (repo_copy / "x.py").write_text("x", encoding="utf-8")

    task = BenchTask(
        id="a", goal="g", setup=lambda d: None, grade=lambda d, o: (True, ""),
        isolated_root=isolated_root,
    )
    task.cleanup()
    assert not isolated_root.exists()
    assert (canonical / "keep.txt").exists()
    assert task.isolated_root is None
    task.cleanup()  # 幂等：已经删过不该抛错


def test_cleanup_failure_does_not_kill_run(tmp_path, monkeypatch, capsys):
    """finally 里的清理失败不能中止整批题。

    真实事故（2026-11-05 确认冒烟）：worker 超时被强杀后，它派生的 pytest
    仍占着 repo/，rmtree 抛 WinError 32，异常从 finally 冒出去，第二题没跑。
    """
    import local_bench.bench_task as bt

    def boom(_path):
        raise PermissionError(32, "in use")

    monkeypatch.setattr(bt, "rmtree_force", boom)
    monkeypatch.setattr(bt.time, "sleep", lambda s: None)

    root = tmp_path / "sandboxes" / "run__a"
    root.mkdir(parents=True)
    task = BenchTask(
        id="a", goal="g", setup=lambda d: None, grade=lambda d, o: (True, ""),
        isolated_root=root,
    )

    task.cleanup()  # 不抛
    assert task.isolated_root is None
    assert "删不掉" in capsys.readouterr().out


def test_prepare_sandbox_does_not_reinit_existing_baseline(repo):
    from run_eval import _prepare_sandbox

    def head() -> str:
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip()

    before = head()
    (repo / "untracked.txt").write_text("x", encoding="utf-8")
    _prepare_sandbox(repo)
    assert head() == before
    assert (repo / "untracked.txt").exists()


def test_prepare_sandbox_initializes_dir_nested_in_outer_repo(repo):
    """沙盒落在别的仓库内部时，不能被外层 .git 冒充。"""
    from run_eval import _prepare_sandbox

    inner = repo / "inner_sandbox"
    inner.mkdir()
    (inner / "a.py").write_text("x = 1\n", encoding="utf-8")
    _prepare_sandbox(inner)
    assert (inner / ".git").exists()


# ---------------------------------------------------------------------------
# 判分回读 —— 超时/崩溃不能覆盖已完成的判分
# ---------------------------------------------------------------------------

def _write_sidecar(grader: Path, run_id: str, passed: bool) -> None:
    grader.mkdir(parents=True, exist_ok=True)
    (grader / "agent_grade.json").write_text(json.dumps({
        "run_id": run_id,
        "passed": passed,
        "reason": "F2P 1 个全过，P2P 无回归",
        "test_files": ["tests/test_x.py"],
        "agent_touched_test_files": [],
        "f2p": {"counts": {"PASSED": 1}, "unmatched": []},
        "p2p": {"counts": {"PASSED": 84}, "unmatched": []},
    }), encoding="utf-8")


def test_enrich_reads_back_grade_completed_before_timeout(tmp_path):
    """超时强杀不能覆盖已经落盘的判分结论（seaborn-3190 回归）。

    真实事故：判分器已经判完（F2P 1/1、P2P 84/84 全过），进程随后挂死，
    超时分支写死 passed=False，聚合时被算成失败。sidecar 的 run_id 对得上
    就说明它是本题判分器写的 —— 以它为准；outcome 仍保留 timeout。
    """
    from local_bench.agent_eval import _enrich
    from metrics import TaskReport

    grader = tmp_path / "grader"
    _write_sidecar(grader, "run-1", passed=True)
    task = BenchTask(
        id="mwaskom__seaborn-3190", goal="g",
        setup=lambda d: None, grade=lambda d, o: (True, ""),
        workspace=_ws(tmp_path / "repo", grader),
    )
    report = TaskReport(
        task_id=task.id, passed=False,
        grader_reason="任务超时（超过 5400s 未完成，已强杀子进程）",
        outcome="timeout", trace=[],
    )

    _enrich(report, task, "run-1")

    assert report.passed is True
    assert report.meta["grade_override"] is True
    assert report.meta["graded_before_timeout"] is True
    assert report.meta["f2p_counts"] == {"PASSED": 1}
    assert report.meta["p2p_counts"] == {"PASSED": 84}
    assert "判分回读" in report.grader_reason
    assert report.outcome == "timeout"      # 进程状态不改，只改结论


def test_enrich_ignores_sidecar_from_another_run(tmp_path):
    """上一次运行留下的 sidecar 不能给这一次记 PASS。"""
    from local_bench.agent_eval import _enrich
    from metrics import TaskReport

    grader = tmp_path / "grader"
    _write_sidecar(grader, "run-old", passed=True)
    task = BenchTask(
        id="a", goal="g", setup=lambda d: None, grade=lambda d, o: (True, ""),
        workspace=_ws(tmp_path / "repo", grader),
    )
    report = TaskReport(
        task_id="a", passed=False, grader_reason="超时", outcome="timeout", trace=[])

    _enrich(report, task, "run-new")

    assert report.passed is False
    assert "grade_override" not in report.meta
