"""让 evals/ 下的测试能 import 项目顶层包（tools / core / memory 等）。

pytest 默认只会把测试文件所在目录加入 sys.path，这里显式把项目根目录
插入最前，保证 ``import tools`` / ``import core`` 能正确解析。
"""

import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# evals/ 目录本身也要进 sys.path，这样同目录的 metrics.py / tasks.py 能被直接 import
_EVALS_DIR = Path(__file__).resolve().parent
if str(_EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(_EVALS_DIR))

# local_run/ 下是**独立脚本**，不是 pytest 模块：它们自带 check() 计数并在
# 模块末尾 sys.exit()，被 pytest 收集会抛 SystemExit 直接打断整个收集过程
# （报 INTERNALERROR，连别的文件一起跑不了）。
# 它们本来就该用 `python evals/local_run/xxx.py` 跑 —— 这里显式排除。
collect_ignore_glob = [
    "reports/dev_acceptance/*",
    "reports/dev_acceptance/**",
    "local_run/*.py",
    # local_bench 的工作区里是**别的仓库的源码**（pytest/flask/...），
    # 里面有上百个 test_*.py。不排除的话 `pytest evals/` 会把它们当本项目
    # 的测试收集，报 1500+ 个 collection error。
    "local_bench/_work/*",
    "local_bench/_work/**",
]
