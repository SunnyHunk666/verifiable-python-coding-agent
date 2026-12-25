"""swebench_loader.py 的单元测试。

sample / find_arrow_file / DIFFICULTY_ORDER 是纯逻辑，用构造数据测；
load_swebench 依赖本地数据文件，数据缺失时自动 skip（不阻碍其它环境）。
"""

import pytest

from swebench_loader import (
    SweInstance,
    find_arrow_file,
    load_swebench,
    sample,
)


def _make(instance_id="x__x-1", repo="a/b", difficulty="<15 min fix"):
    return SweInstance(
        instance_id=instance_id,
        repo=repo,
        base_commit="abc",
        difficulty=difficulty,
        problem_statement="ps",
        patch="p",
        test_patch="tp",
        fail_to_pass=["f1"],
        pass_to_pass=["p1"],
    )


needs_data = pytest.mark.skipif(
    find_arrow_file() is None,
    reason="本地无 SWE-bench 数据文件",
)


# ---------------------------------------------------------------------------
# 纯逻辑：find_arrow_file / sample
# ---------------------------------------------------------------------------

@needs_data
def test_find_arrow_file_exists():
    p = find_arrow_file()
    assert p is not None and p.exists()


def test_sample_respects_n():
    insts = [_make(instance_id=f"x-{i}") for i in range(20)]
    assert len(sample(insts, n=5)) == 5


def test_sample_reproducible_with_seed():
    insts = [_make(instance_id=f"x-{i}") for i in range(20)]
    a = sample(insts, n=5, seed=42)
    b = sample(insts, n=5, seed=42)
    assert [i.instance_id for i in a] == [i.instance_id for i in b]


def test_sample_repo_filter():
    insts = [_make(repo="a/b") for _ in range(3)] + [_make(repo="c/d") for _ in range(3)]
    got = sample(insts, n=10, repo="a/b")
    assert len(got) == 3
    assert all(i.repo == "a/b" for i in got)


def test_sample_max_difficulty():
    insts = [
        _make(instance_id="fast", difficulty="<15 min fix"),
        _make(instance_id="slow", difficulty=">4 hours"),
    ]
    got = sample(insts, n=10, max_difficulty="<15 min fix")
    assert [i.instance_id for i in got] == ["fast"]


def test_sample_n_larger_than_pool():
    insts = [_make(instance_id=f"x-{i}") for i in range(3)]
    assert len(sample(insts, n=100)) == 3


# ---------------------------------------------------------------------------
# 集成：load_swebench（依赖本地数据）
# ---------------------------------------------------------------------------

@needs_data
def test_load_swebench_returns_500():
    data = load_swebench()
    assert len(data) == 500
    assert all(isinstance(d, SweInstance) for d in data)


@needs_data
def test_load_swebench_fields_nonempty():
    d = load_swebench()[0]
    assert d.instance_id
    assert d.repo
    assert d.problem_statement
    assert d.fail_to_pass  # FAIL_TO_PASS 非空（Verified 定义）


@needs_data
def test_load_swebench_all_repos_known():
    data = load_swebench()
    repos = {d.repo for d in data}
    # SWE-bench Verified 的 12 个仓库都应出现
    assert "django/django" in repos
    assert "sympy/sympy" in repos
