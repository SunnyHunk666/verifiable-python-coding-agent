"""local_bench 的纯逻辑测试（不 clone 仓库、不建 venv、不跑测试）。

真正跑题的那部分（fetch/envs/validate）不放进单元测试：它要 clone 仓库、
建 venv、跑真实测试，几分钟起步，放进 `pytest evals/` 会让整个套件不可用。
这里只锁住最容易悄悄错的三件事：
    ① 版本号比较与补丁文件数统计
    ② 数据集里的截断节点 id 能被前缀匹配到
    ③ 垃圾节点（`[100%]`）会被判成 bad_data，而不是拿去跑
"""

from __future__ import annotations

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from local_bench import data as bench_data
from local_bench.fetch import _is_git_repo, _write_grader_files, rmtree_force
from local_bench.runner import _files_of, _parse_outcomes, _resolve
from local_bench.validate import _bad_nodes

_GIT = shutil.which("git")


def test_version_key_orders_numerically_not_lexically():
    # 字符串比较会把 "2022.03" 排在 "0.12" 前面；必须按数字比
    assert bench_data.version_key("2022.03") > bench_data.version_key("0.12")
    assert bench_data.version_key("7.2") < bench_data.version_key("7.10")
    assert bench_data.version_key("") == (0, 0)


def test_diff_files_counts_only_file_headers():
    patch = (
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
        "diff --git a/src/b.py b/src/b.py\n--- a/src/b.py\n+++ b/src/b.py\n"
    )
    assert bench_data._diff_files(patch) == {"src/a.py", "src/b.py"}
    assert bench_data._diff_files("") == set()


def test_truncated_node_id_matches_by_prefix():
    """数据集里真实存在的缺陷：参数化 id 少了结尾的 `]`。

    pytest-dev__pytest-10081 的 PASS_TO_PASS 里就有一条
    `...test_setup_inheritance_skipping[test_setup_skip.py-1`。
    等号匹配会 unmatched，前缀匹配才能对上实际节点。
    """
    actual = _parse_outcomes(
        "PASSED testing/test_unittest.py::test_setup_inheritance_skipping[test_setup_skip.py-1]\n"
        "FAILED testing/test_unittest.py::test_other - assert 0\n"
    )
    assert _resolve(
        "testing/test_unittest.py::test_setup_inheritance_skipping[test_setup_skip.py-1", actual
    ) == "PASSED"
    assert _resolve("testing/test_unittest.py::test_other", actual) == "FAILED"
    assert _resolve("testing/test_unittest.py::test_missing", actual) is None


def test_skip_lines_are_not_mistaken_for_outcomes():
    """pytest 的 skip 汇总行只有文件+行号，没有节点 id —— 不能被当成命中。"""
    actual = _parse_outcomes("SKIPPED [1] testing/test_x.py:42: checks unix permissions\n")
    assert actual == {}


def test_bad_nodes_flags_progress_bar_garbage():
    # pytest-dev__pytest-10371 的 PASS_TO_PASS 前三条就是这些
    bad = ("[100%]", "[", "[100%]------------------------------")
    assert _bad_nodes(bad) == list(bad)
    assert _bad_nodes(("testing/test_x.py::test_y", "testing/test_x.py::T::test_y[1]")) == []


def test_files_of_dedupes_and_keeps_order():
    nodes = [
        "testing/b.py::test_1",
        "testing/a.py::test_2",
        "testing/b.py::test_3",
    ]
    assert _files_of(nodes) == ["testing/b.py", "testing/a.py"]


@pytest.mark.skipif(_GIT is None, reason="需要 git")
def test_broken_clone_is_not_mistaken_for_parent_repo(tmp_path):
    """中断的 clone 只留下半个 `.git`，不能被当成可用仓库。

    真实事故：`_work/repos/` 在 OpenClaw 仓库内部，sphinx 的 blobless
    clone 超时被杀后留下一个没有 HEAD 的 `.git`。只用
    `git rev-parse --git-dir` 判断时它会一路向上找到 OpenClaw 自己的
    `.git` 并返回成功，于是坏目录被复用，后面 `git remote add` / `fetch`
    全打在 OpenClaw 仓库上。这里要求 rev-parse 的 toplevel 就是目录本身。
    """
    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run([_GIT, "init", "-q", str(outer)], check=True)

    nested = outer / "nested"
    (nested / ".git").mkdir(parents=True)  # 没有 HEAD，模拟被杀掉的 clone

    assert _is_git_repo(outer) is True
    assert _is_git_repo(nested) is False
    assert _is_git_repo(tmp_path / "missing") is False


def test_grader_files_without_gold_remove_stale_answer(tmp_path):
    """运行期只写 test.patch/meta；历史 validate 留下的 gold.patch 要删掉。

    只「本次不写」不够：文件还在盘上，agent 一句 `cat` 就能抄。
    """
    grader = tmp_path / "grader"
    grader.mkdir()
    (grader / "gold.patch").write_text("SECRET ANSWER", encoding="utf-8")
    cand = SimpleNamespace(
        instance_id="pytest-dev__pytest-1",
        repo="pytest-dev/pytest",
        version="7.4",
        base_commit="abc123",
        fail_to_pass=["testing/test_x.py::test_fix"],
        pass_to_pass=["testing/test_x.py::test_keep"],
    )
    text = {
        "test_patch": "test patch",
        "patch": "SECRET ANSWER",
        "problem_statement": "fix it",
    }

    _write_grader_files(grader, cand, text, with_gold=False)

    assert not (grader / "gold.patch").exists()
    assert (grader / "test.patch").read_text(encoding="utf-8") == "test patch"
    meta = json.loads((grader / "meta.json").read_text(encoding="utf-8"))
    assert meta["fail_to_pass"] == ["testing/test_x.py::test_fix"]
    assert meta["pass_to_pass"] == ["testing/test_x.py::test_keep"]


def test_rmtree_force_removes_readonly_files(tmp_path):
    """git 的 pack 文件和 venv 里的 exe 都是只读的。

    真实事故：`--force` 重建 sphinx 工作树时，`.git/objects/pack/*.idx`
    是只读的，`shutil.rmtree` 直接 WinError 5，11 道题全被判成 error。
    """
    target = tmp_path / "readonly"
    (target / "deep").mkdir(parents=True)
    f = target / "deep" / "pack.idx"
    f.write_bytes(b"x")
    f.chmod(0o444)

    rmtree_force(target)
    assert not target.exists()
    # 目录本来就不存在时不应抛错（ensure_clone 会复用这个行为）
    rmtree_force(target)


def test_load_candidates_never_returns_out_of_shape_rows():
    try:
        cands = bench_data.load_candidates(repos=["pytest-dev/pytest"])
    except FileNotFoundError:
        pytest.skip("本机没有完整版 arrow")
    assert cands, "pytest 应该有候选"
    for c in cands:
        assert 1 <= len(c.fail_to_pass) <= 5
        assert len(c.pass_to_pass) <= 100
        assert c.n_patch_files <= 2
        assert c.base_commit
