"""在本地真仓库上跑 SWE-bench 实例，不走 Docker / conda。

和 `evals/local_run/` 的区别：
    local_run 跑的是**降维任务**（把 bug 抄成一个自包含文件），判分靠断言；
    这里是**原始仓库 + 原始测试**，判分靠 SWE-bench 的 FAIL_TO_PASS /
    PASS_TO_PASS 节点，和官方口径一致。

为什么不用官方镜像：
    官方是每个 instance 一个 Docker 镜像，455 题 ≈ 455 个镜像（几十到几百 GB）。
    这里换一条路：每个 (repo, version) 建一个 venv，测试用 PYTHONPATH 指向
    该题的工作树。代价是版本/依赖要自己钉，收益是环境数从 455 降到几十个。

模块分工：
    data.py      —— 读完整版 arrow、按「轻仓库 + 版本 + 题目形状」筛候选
    fetch.py     —— 取 base_commit 的工作树、抹掉 git 历史、建 baseline commit
    envs.py      —— 每个 (repo, version) 一个 venv，只装依赖不装被测包
    runner.py    —— 在工作树里跑 pytest 节点，返回机器可读结果
    validate.py  —— 三重门：buggy 上 F2P 必须失败、gold 上 F2P 必须通过、
                    gold 上 P2P 必须通过

所有脚本都在项目根目录下这样跑：
    python evals/local_bench/validate.py --repo pytest-dev/pytest --version 7.2
"""
