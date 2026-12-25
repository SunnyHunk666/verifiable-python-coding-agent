"""agent_eval 的抽样逻辑测试（不跑 agent、不碰网络）。

这里的核心不是「抽样能跑」，而是**样本不能有选择偏差**：
`--limit N` 取的是按验证耗时排序的前 N，会系统性偏向测试跑得快的仓库；
分层抽样才能让 60 题的通过率代表 117 题。种子必须可复现。
"""

from __future__ import annotations

import collections
import json
from types import SimpleNamespace

import pytest

from local_bench.agent_eval import (
    _done_ids,
    external_repo_reads,
    main,
    stratified_sample,
)

# 和真实验证集同形状：117 题，7 个仓库
_LAYOUT = [
    ("a/a", 43), ("b/b", 26), ("c/c", 15), ("d/d", 14),
    ("e/e", 8), ("f/f", 7), ("g/g", 4),
]


def _cands() -> list:
    """按「验证耗时」已经排好序的候选（用 id 模拟顺序）。"""
    out = []
    for repo, n in _LAYOUT:
        for i in range(n):
            out.append(SimpleNamespace(instance_id=f"{repo}__{i}", repo=repo))
    return out


def _counts(cands) -> collections.Counter:
    return collections.Counter(c.repo for c in cands)


def test_stratified_sample_follows_repo_proportions():
    picked = stratified_sample(_cands(), 60, seed=7)
    counts = _counts(picked)

    assert len(picked) == 60
    # 最大余数法的精确配额（117 → 60）
    assert counts == collections.Counter({
        "a/a": 22, "b/b": 13, "c/c": 8, "d/d": 7,
        "e/e": 4, "f/f": 4, "g/g": 2,
    })


def test_stratified_sample_is_reproducible_and_seed_sensitive():
    first = [c.instance_id for c in stratified_sample(_cands(), 60, seed=7)]
    same = [c.instance_id for c in stratified_sample(_cands(), 60, seed=7)]
    other = [c.instance_id for c in stratified_sample(_cands(), 60, seed=8)]

    assert first == same
    assert set(first) != set(other)


def test_stratified_sample_keeps_input_order():
    """运行顺序仍按验证耗时升序 —— 抽样只决定选谁，不重排。"""
    cands = _cands()
    picked = stratified_sample(cands, 60, seed=7)
    order = {c.instance_id: i for i, c in enumerate(cands)}
    positions = [order[c.instance_id] for c in picked]
    assert positions == sorted(positions)


def test_stratified_sample_includes_small_repos():
    """最小的仓库只有 4 题，抽样不能把它整体挤掉。"""
    picked = stratified_sample(_cands(), 20, seed=7)
    assert _counts(picked)["g/g"] >= 1


def test_stratified_sample_returns_everything_when_n_too_large():
    cands = _cands()
    assert [c.instance_id for c in stratified_sample(cands, len(cands) + 5, seed=7)] \
        == [c.instance_id for c in cands]


def test_sample_and_limit_are_mutually_exclusive():
    with pytest.raises(SystemExit):
        main(["--sample", "10", "--limit", "5", "--list"])


def test_external_repo_reads_flags_sibling_tasks_and_grader():
    trace = [
        {"tool_calls": [{
            "name": "bash",
            "arguments": 'cd D:/p/_work/tasks/pylint-dev__pylint-5743/repo && ls',
        }]},
        {"tool_calls": [
            {"name": "bash", "arguments":
             'cd D:/p/_work/tasks && cat pylint-dev__pylint-6059/repo/x.py'},
            {"name": "read", "arguments":
             '{"path": "D:/p/_work/grader/sphinx-doc__sphinx-1/gold.patch"}'},
        ]},
    ]

    found = external_repo_reads("pylint-dev__pylint-5743", trace)

    assert found["cross_task_repos"] == ["pylint-dev__pylint-6059"]
    assert found["read_grader_dir"] is True


def test_external_repo_reads_ignores_own_repo():
    trace = [{"tool_calls": [{
        "name": "bash",
        "arguments": "cd D:/p/_work/tasks/demo__task-1/repo && git status",
    }]}]

    assert external_repo_reads("demo__task-1", trace) == {
        "cross_task_repos": [], "read_grader_dir": False}


def test_external_repo_reads_ignores_own_isolated_copy():
    """B 方案目录名是 `<run_id>__<instance>`，不能被记成兄弟题。

    真实事故（2026-11-05 冒烟）：pytest-8641 的审计结果是
    `['20261105_174857_04b94c__pytest-dev__pytest-8641']` —— 先匹配到的
    是整串「run_id + 自己的 id」，于是干净的题被标成被污染。
    """
    trace = [{"tool_calls": [
        {"name": "bash", "arguments":
         'cd "D:/tmp/openclaw-bench-tmp/sandboxes/'
         '20261105_174857_04b94c__pytest-dev__pytest-8641/repo" && ls'},
        {"name": "read", "arguments":
         '{"path": "D:/tmp/openclaw-bench-tmp/sandboxes/'
         '20261105_174857_04b94c__pytest-dev__pytest-8641/repo/x.py"}'},
    ]}]

    assert external_repo_reads("pytest-dev__pytest-8641", trace) == {
        "cross_task_repos": [], "read_grader_dir": False}


def test_external_repo_reads_flags_sibling_isolated_copy():
    trace = [{"tool_calls": [{
        "name": "bash", "arguments":
        'cat ../20261105_174857_04b94c__pylint-dev__pylint-6059/repo/x.py',
    }]}]

    assert external_repo_reads("pylint-dev__pylint-5743", trace)[
        "cross_task_repos"] == ["pylint-dev__pylint-6059"]


def test_sweep_stale_sandboxes_removes_only_old_dirs(tmp_path, monkeypatch):
    """被强杀留下的副本要能自动收掉，但不能误删正在跑的其他分片。"""
    import os
    import time

    from local_bench import agent_eval

    sandboxes = tmp_path / "sandboxes"
    old = sandboxes / "old__demo__task-1"
    fresh = sandboxes / "fresh__demo__task-2"
    for d in (old, fresh):
        d.mkdir(parents=True)
        (d / "x.py").write_text("x", encoding="utf-8")

    now = time.time()
    os.utime(old, (now - 48 * 3600, now - 48 * 3600))

    monkeypatch.setattr(agent_eval, "TMP", tmp_path)
    agent_eval.sweep_stale_sandboxes(max_age_h=24)

    assert not old.exists()
    assert fresh.exists()


def test_done_ids_ignores_tasks_that_never_ran(tmp_path):
    """预算耗尽后每条都是 error/0 调用；这些题必须重跑，不能被 resume 跳过。"""
    path = tmp_path / "progress.jsonl"
    rows = [
        {"task_id": "ran", "outcome": "done", "llm_calls": 12, "trace_steps": 12},
        {"task_id": "budget_failed", "outcome": "error", "llm_calls": 0, "trace_steps": 0},
        # 超时被杀：llm_calls 记 0（子进程没来得及写结果），但轨迹有内容
        {"task_id": "timed_out", "outcome": "timeout", "llm_calls": 0, "trace_steps": 9},
        {"task_id": "legacy", "outcome": "done"},          # 老行没有这两个字段
    ]
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    assert _done_ids(path) == {"ran", "timed_out", "legacy"}
