"""Locate a project workspace and detect its test infrastructure."""
from __future__ import annotations

from pathlib import Path


# 工作区里出现这些文件，说明「跑测试」是一个可执行的验收方式。
_TEST_CONFIG_FILES = (
    "pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg", "setup.py",
    "package.json", "go.mod", "Cargo.toml", "Makefile",
    "build.gradle", "build.gradle.kts", "pom.xml",
)


def find_workspace(start: Path) -> Path:
    """从 start 向上找最近的 .git 目录；没有就返回 start。

    评测的沙盒目录通常不是 git 仓库，此时 start 就是工作区，
    不能一路退到盘符根目录。
    """
    try:
        cur = start.resolve()
    except OSError:
        return start
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return cur


def has_test_infra(root: Path) -> bool:
    """这个工作区有没有「跑测试」的抓手。

    只看配置文件和 tests/ 目录，不做全盘 glob —— 在大仓库上
    递归找 test_*.py 会把一次解析拖成几秒，而配置/目录已经够用。
    """
    try:
        if (root / "tests").is_dir() or (root / "test").is_dir():
            return True
        if any((root / name).exists() for name in _TEST_CONFIG_FILES):
            return True
        for entry in root.iterdir():
            name = entry.name
            if name.startswith("test_") and name.endswith(".py"):
                return True
    except OSError:
        return False
    return False
