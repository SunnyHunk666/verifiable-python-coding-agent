"""读完整版 SWE-bench（2294 条），筛出「本地能跑」的候选。

为什么用完整版而不是 Verified（500 条）：
    Verified 里小仓库只有 27 题（requests 8 / pytest 16 / seaborn 2 /
    flask 1），做配对比较和重跑方差研究样本太小。完整版里同样这几个
    小仓库有 253 题，筛完版本和题目形状后还剩一百多题，置信区间从
    ±19pp 缩到 ±8pp 量级，才够下结论。

三条筛选：
    1. 仓库轻      —— 依赖纯 Python 或已有 wheel，不需要系统级编译
    2. 版本不太老  —— 能在 Python 3.9 上装起来（本机现成有 3.9/3.12）
    3. 题目形状小  —— 补丁 ≤max_patch_files、F2P ≤max_f2p、P2P ≤max_p2p；
                      形状小 = 单次验证测试跑得快，适合成规模跑

⚠️ 完整版**没有经过人工审核**（Verified 才是）。所以筛出来的题必须
   再过 validate.py 的三重门，不能直接信。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pyarrow.ipc as ipc

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_FULL_GLOB = "dataset/swebenchall/**/swe-bench-test.arrow"
_VERIFIED_GLOB = "dataset/swebench/**/swe-bench_verified-test.arrow"

# 轻仓库的最低版本门。低于这个版本的依赖在 Python 3.9 上要么装不上、
# 要么需要老 numpy/pandas（例如 xarray 0.12 需要 pandas 0.24，没有
# cp39 的 wheel）。
MIN_VERSION: dict[str, tuple[int, int]] = {
    "psf/requests": (2, 0),
    "pallets/flask": (2, 0),
    "mwaskom/seaborn": (0, 11),
    "pytest-dev/pytest": (6, 0),
    "pylint-dev/pylint": (2, 13),
    "pydata/xarray": (2022, 3),
    "sphinx-doc/sphinx": (5, 0),
}

# 每个仓库在项目里的克隆名（一批题目共用一个 clone，按 base_commit 导工作树）
CLONE_NAME = {
    "psf/requests": "requests",
    "pallets/flask": "flask",
    "mwaskom/seaborn": "seaborn",
    "pytest-dev/pytest": "pytest",
    "pylint-dev/pylint": "pylint",
    "pydata/xarray": "xarray",
    "sphinx-doc/sphinx": "sphinx",
}

# 被测包的工作树内位置（测试时加进 PYTHONPATH）。
# pytest 是 src 布局，其余几个是扁平布局。新增仓库先确认这一项。
PACKAGE_ROOT = {
    "pytest-dev/pytest": "src",
    "pallets/flask": "src",
    "mwaskom/seaborn": "",
    "pylint-dev/pylint": "",
    "pydata/xarray": "",
    "sphinx-doc/sphinx": "",
    "psf/requests": "",
}

# pip 安装时需要带上的 extras（测试依赖）。None = 只装运行依赖。
INSTALL_EXTRAS = {
    "pytest-dev/pytest": "testing",
    # sphinx 的 tests/ 要 docutils/html5lib 等，setup.py 的 [test] extra 里
    # 写全了；seaborn 没有 extras，测试依赖放在 envs.PINS 里。
    "sphinx-doc/sphinx": "test",
    # flask 的 tests 里有 async 测试和 dotenv 测试，官方用这两个 extra
    "pallets/flask": "async,dotenv",
    # pylint 的测试要 gitpython（testutil），其余测试依赖在 envs.PINS
    "pylint-dev/pylint": "testutil",
}


@dataclass(frozen=True)
class Candidate:
    """一条通过静态筛选的实例。validate.py 会在此基础上再跑三重门。"""

    instance_id: str
    repo: str
    version: str
    base_commit: str
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    n_patch_files: int
    n_test_files: int
    hints_present: bool
    in_verified: bool
    problem_statement: str
    # SWE-bench 官方装环境用的 commit（不是 base_commit）。多数实例两者相同，
    # 但有些 PR 的 base 比「环境还能正常安装」的那个 commit 更早，setup 文件
    # 里还没补上代码已经 import 的依赖（pylint 2.14 缺 tomlkit 就是这样）。
    env_setup_commit: str = ""


def find_full_arrow(root: Path | None = None) -> Path:
    root = root or _PROJECT_ROOT
    matches = sorted(root.glob(_FULL_GLOB))
    if not matches:
        raise FileNotFoundError(
            f"未找到完整版数据（glob: {_FULL_GLOB}）。"
            "运行 dataset/get_swe_bench_vertified.py 里的 getswe() 下载。"
        )
    return matches[0]


def find_verified_arrow(root: Path | None = None) -> Path | None:
    matches = sorted((root or _PROJECT_ROOT).glob(_VERIFIED_GLOB))
    return matches[0] if matches else None


def _read_arrow(path: Path) -> list[dict]:
    with ipc.open_stream(str(path)) as reader:
        table = reader.read_all()
    return table.to_pylist()


def _diff_files(patch: str) -> set[str]:
    return set(re.findall(r"^diff --git a/(\S+)", patch or "", re.M))


def version_key(version: str) -> tuple[int, int]:
    m = re.match(r"(\d+)\.(\d+)", version or "")
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def load_candidates(
    *,
    repos: list[str] | None = None,
    max_patch_files: int = 2,
    max_f2p: int = 5,
    max_p2p: int = 100,
    root: Path | None = None,
) -> list[Candidate]:
    """按三条筛选返回候选，按 (repo, version, instance_id) 排序。"""
    root = root or _PROJECT_ROOT
    rows = [_row_to_dict(r) for r in _read_arrow(find_full_arrow(root))]

    verified_path = find_verified_arrow(root)
    verified_ids = (
        {r["instance_id"] for r in _read_arrow(verified_path)}
        if verified_path is not None
        else set()
    )

    wanted = set(repos) if repos else set(MIN_VERSION)
    out: list[Candidate] = []
    for row in rows:
        repo = row["repo"]
        if repo not in wanted or repo not in MIN_VERSION:
            continue
        if version_key(row["version"]) < MIN_VERSION[repo]:
            continue

        patch_files = _diff_files(row.get("patch", ""))
        if len(patch_files) > max_patch_files:
            continue
        f2p = tuple(row.get("FAIL_TO_PASS") or [])
        p2p = tuple(row.get("PASS_TO_PASS") or [])
        if not f2p or len(f2p) > max_f2p or len(p2p) > max_p2p:
            continue

        out.append(
            Candidate(
                instance_id=row["instance_id"],
                repo=repo,
                version=row["version"],
                base_commit=row["base_commit"],
                fail_to_pass=f2p,
                pass_to_pass=p2p,
                n_patch_files=len(patch_files),
                n_test_files=len(_diff_files(row.get("test_patch", ""))),
                hints_present=bool(row.get("hints_text")),
                in_verified=row["instance_id"] in verified_ids,
                problem_statement=row.get("problem_statement", ""),
                env_setup_commit=row.get("environment_setup_commit") or "",
            )
        )

    out.sort(key=lambda c: (c.repo, version_key(c.version), c.instance_id))
    return out


def _row_to_dict(row: dict) -> dict:
    """arrow 的 list 列在部分环境里是 numpy array，统一成 list。"""
    out = dict(row)
    for key in ("FAIL_TO_PASS", "PASS_TO_PASS"):
        val = out.get(key)
        if val is not None and not isinstance(val, list):
            out[key] = list(val)
    return out


def summarize(cands: list[Candidate]) -> list[dict]:
    """按 (repo, version) 汇总，供命令行打印。"""
    from collections import Counter

    by_env: dict[tuple[str, str], list[Candidate]] = {}
    for c in cands:
        by_env.setdefault((c.repo, c.version), []).append(c)

    rows = []
    for (repo, version), items in sorted(
        by_env.items(), key=lambda kv: (-len(kv[1]), kv[0])
    ):
        rows.append(
            {
                "repo": repo,
                "version": version,
                "n": len(items),
                "verified": sum(1 for c in items if c.in_verified),
                "env_key": f"{CLONE_NAME[repo]}-{version}",
            }
        )
    return rows


def instance_bytes(c: Candidate) -> int:
    """粗估一题的文本量（problem_statement 长度），用于挑小题。"""
    return len(c.problem_statement)
