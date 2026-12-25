"""评测进程用的临时目录：必须放在 OpenClaw 仓库之外。

为什么不能放在 `_work/tmp`：
    pytest 的 `tmp_path` / `pytester` 会把临时目录建在 TEMP 下面，而 pytest
    找配置文件的顺序是「参数路径本身 → 各级祖先目录」。临时目录一旦落在仓库
    内部，内层 pytest（pytest 自己的测试用 pytester 再跑一遍 pytest）就会在
    祖先目录里找到宿主的 `pytest.ini`，`addopts` / `rootdir` 全被污染。

    实测 pytest 6.2 的 `testing/test_skipping.py`：TEMP 指向 `_work/tmp`
    时 33 个测试因为内层输出对不上而失败（buggy / gold 都一样），把 TEMP
    移到仓库外后 85 个全过。

所以放在仓库的**同级目录**（仍在 D 盘）：既避开祖先配置搜索，又不往 C 盘
写。C 盘只剩不到 2GB，而整套环境跑下来临时目录能到几百 MB。
"""

from __future__ import annotations

from pathlib import Path

_PKG = Path(__file__).resolve().parent  # evals/local_bench
_REPO = _PKG.parent.parent              # OpenClaw 仓库根目录
TMP = _REPO.parent / "openclaw-bench-tmp"


def ensure() -> Path:
    TMP.mkdir(parents=True, exist_ok=True)
    return TMP
