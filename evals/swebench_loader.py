"""SWE-bench Verified 数据接入层（用 pyarrow 直读，不依赖 datasets 库）。

数据文件是 Arrow IPC stream 格式，位于：
    dataset/swebench/SWE-bench___swe-bench_verified/default/<hash>/swe-bench_verified-test.arrow

用 pyarrow.ipc 直接读取，避免引入 datasets 这个重依赖。

本模块只做「读取 + 抽样 + 浏览」，不负责执行评测。执行评测需要
clone 真实仓库（django/sympy/astropy...）+ 每仓库依赖环境 + 跑真实测试，
成本对轻量项目过高，另见项目里的说明。

用法：
    from swebench_loader import load_swebench, sample
    data = load_swebench()                              # 500 个实例
    easy = sample(data, n=10, max_difficulty="<15 min fix")   # 抽 10 个最快档
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path

import pyarrow.ipc as ipc

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_ARROW_GLOB = "dataset/swebench/**/swe-bench_verified-test.arrow"

# SWE-bench 官方难度标签，按耗时排序（用于 max_difficulty 过滤）
DIFFICULTY_ORDER = {
    "<15 min fix": 0,
    "15 min - 1 hour": 1,
    "1-4 hours": 2,
    ">4 hours": 3,
}


@dataclass
class SweInstance:
    """SWE-bench 的一个实例（issue + gold patch + 判分测试）。"""

    instance_id: str
    repo: str
    base_commit: str
    difficulty: str
    problem_statement: str
    patch: str          # 黄金修复（gold patch）
    test_patch: str     # 判分用的隐藏测试 patch
    fail_to_pass: list[str]    # 修复前失败、修复后应通过的测试
    pass_to_pass: list[str]    # 修复前后都应通过的测试（防回归）
    image: str = ""     # 官方评测用的 Docker 镜像


def find_arrow_file(root: Path | None = None) -> Path | None:
    """自动定位本地 arrow 数据文件（HF 缓存的 hash 目录名会变，用 glob 兜住）。"""
    root = root or _PROJECT_ROOT
    matches = sorted(root.glob(_ARROW_GLOB))
    return matches[0] if matches else None


def load_swebench(path: str | Path | None = None) -> list[SweInstance]:
    """读取全部 SWE-bench Verified 实例。"""
    arrow_path = Path(path) if path else find_arrow_file()
    if arrow_path is None or not arrow_path.exists():
        raise FileNotFoundError(
            f"未找到 SWE-bench 数据文件（glob: {_ARROW_GLOB}）。"
            "请确认 dataset/swebench/ 下已下载 SWE-bench_Verified。"
        )

    with ipc.open_stream(str(arrow_path)) as reader:
        table = reader.read_all()

    instances: list[SweInstance] = []
    for i in range(table.num_rows):
        row = {c: table.column(c)[i].as_py() for c in table.column_names}
        instances.append(
            SweInstance(
                instance_id=row["instance_id"],
                repo=row["repo"],
                base_commit=row["base_commit"],
                difficulty=row.get("difficulty", ""),
                problem_statement=row["problem_statement"],
                patch=row.get("patch", ""),
                test_patch=row.get("test_patch", ""),
                fail_to_pass=row.get("FAIL_TO_PASS", []),
                pass_to_pass=row.get("PASS_TO_PASS", []),
                image=row.get("image", ""),
            )
        )
    return instances


def sample(
    instances: list[SweInstance],
    n: int = 10,
    seed: int | None = 0,
    repo: str | None = None,
    max_difficulty: str | None = None,
) -> list[SweInstance]:
    """抽样，支持按仓库和难度上限过滤，固定 seed 保证可复现。

    Args:
        n: 抽取数量（超过池子大小则全取）。
        seed: 随机种子，默认 0（可复现）；传 None 则每次不同。
        repo: 只取指定仓库（如 "django/django"）。
        max_difficulty: 只取耗时 <= 该档的实例（如 "<15 min fix"）。
    """
    pool = instances
    if repo is not None:
        pool = [i for i in pool if i.repo == repo]
    if max_difficulty is not None:
        cap = DIFFICULTY_ORDER.get(max_difficulty, 3)
        pool = [i for i in pool if DIFFICULTY_ORDER.get(i.difficulty, 3) <= cap]

    rng = random.Random(seed)
    return rng.sample(pool, min(n, len(pool)))
