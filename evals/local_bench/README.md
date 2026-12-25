# local_bench —— 在本地跑完整版 SWE-bench

本机 Python 模式直接从**完整版** SWE-bench（2294 条）里挑环境轻、形状小的题，
在 Windows 上把「工作树 → 环境 → 判分」整条链路复现出来。解释器按仓库选：
pytest / seaborn / sphinx / pylint 用 3.9，flask 2.3 用 3.11
（见 `envs.py` 的 `PYTHON_TAG`，理由见坑 13）。

## Structured 意图评测

`evals/web_intent_acceptance.py` 使用当前 Web 路由检查功能、写入范围和交付约束。
历史级联和混合规划的对照结果保存在 `evals/reports/`。

## 仓库交付评测


仓库评测使用 `repo_docker_qualified.json` 中已通过 Docker 校准的 SWE-bench issue。每道题读取预设工作流，启动前用固定的镜像 ID 验证旧版出现预期失败、上游修复版通过，并要求已标注的回归节点在两版均通过。实现题用上游测试评价提交；测试生成题将新测试分别放到旧版和修复版执行。命令会调用项目已配置的模型。

2026-11-28 的清单从 142 道候选中收录 99 道，覆盖 7 个仓库，包含完整的旧 30 题与 69 道新增题。工作流分布为修复 52、功能开发 15、测试生成 32。pytest 占 50 道，阅读汇总时可按项目和新旧题分组比较。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.local_bench.repo_pilot --suite docker-qualified --with-build --run --timeout 600 --max-steps 48 --calibration-timeout 120 --output "evals/reports/rq_$(Get-Date -Format yyyyMMdd_HHmmss)"
```

每题结束后更新输出目录里的 `results.json`。整轮结束的 `summary` 分开统计工作流完成、独立判分通过、两者不一致及判分异常，并分别列出旧 30 题和新增题。分批时在同一命令中依次添加 `--shard 1/4` 至 `--shard 4/4`，每批使用独立输出目录。四批合起来覆盖同一份清单。以上两项结果分别衡量路由能力和给定工作流下的交付能力。

清单按上游 instance ID 去重，保留基础提交、镜像 ID、两份上游补丁的散列值和两个版本的节点统计。实际运行会再次校准并记录本轮镜像。旧 30 题的实现判分沿用每次 60 秒的历史预算；新增实现题的判分与本轮参考版校准共用 `--calibration-timeout`。这两个时限与 Agent 的 `--timeout` 独立。

复核筛题时，可用 `python -m evals.local_bench.prepare_repo_images --help` 查看新增镜像的构建入口，使用现有 `_work/envs` 中的版本锁。随后运行 `python -m evals.local_bench.screen_repository_cases --packages original additional flask pytest pylint sphinx xarray seaborn --output evals/reports/rescreen --jobs 2 --timeout 120`。这个入口逐题保存通过与排除记录；构建依赖可以联网，执行题目时容器关闭网络。

## 为什么不用 Verified

Verified 只有 500 条，筛掉重环境后小仓库只剩 27 题（requests 8 / pytest 16 /
seaborn 2 / flask 1），样本太小，通过率的置信区间有 ±19pp，做配对比较没意义。

完整版里同样这些仓库有 253 题，按「补丁 ≤2 文件、F2P ≤5、P2P ≤100」筛完还剩
**134 题 / 34 个环境**。其中只有 19 题与 Verified 重叠——也就是说，直接用
Verified 等于放弃了 115 道本地跑得动的题。

代价是完整版**没有人工审核**。所以这里的题不是「拿来就用」，每条都要先过
三重门；被刷掉的比例本身就是一份数据集质量报告。

## 流水线

```
data.py      读 arrow，静态筛选 → Candidate
fetch.py     git archive <base_commit> 导出无历史工作树 + 写 grader 素材
envs.py      每个 (repo, version) 一个 venv，装依赖、卸被测包、钉版本
runner.py    按**文件**跑 pytest，-rA 拿实际结局，前缀匹配期望节点
validate.py  三重门 + 汇总到 out/validation.json
```

### 两处必须做对的地方

**1. 抹掉 git 历史。** `git clone` 后 checkout 到 base_commit，`.git` 里仍有
之后的提交，包括修复本身——agent 一句 `git log --all` 就能抄答案。这里用
`git archive <commit>` 导出纯工作树，再 `git init` 建一个只有 `baseline`
提交的新仓库。

**2. 关掉换行转换。** Windows 上 `core.autocrlf` 默认 true，导出的源码是 CRLF，
而 SWE-bench 的补丁是 LF。`git apply` 会失败，但 GNU `patch` 能靠 fuzz 混过去，
最后误判成「这道题本身有问题」。所有仓库在 clone/init 之后立刻
`git config core.autocrlf false`。

### 三重门

| 门 | 状态 | 要求 | 失败含义 |
|---|---|---|---|
| 1 区分性 | buggy + test_patch | F2P 必须失败 | 测试测不出 bug，题目没有区分性 |
| 2 可修复性 | + gold patch | F2P 必须全过 | gold 都修不好，环境或数据坏了 |
| 3 无回归 | + gold patch | P2P 全过或 skip | 修好了目标但弄坏了别的行为 |

三道门缺一不可：只过门 2 不看门 1，等于「gold 当然通过」；只过门 2 不看门 3，
等于「拿通过率换回归」。门 3 失败也可能是环境问题（缺依赖、flaky），所以它
是排除坏题的依据，不是「agent 不行」的证据。

## 用法

### 原仓库 Docker 回归

`docker30` 保留 `docker10` 的十道题，再加二十道。每题使用清单指定的本地镜像，
报告里的 `task_groups` 对应原题和新增题，便于分别比较。
如果本机缺少 `openclaw-pytest7-eval:3.9`，可以用已有的两个 pytest 镜像离线构建。

```powershell
docker build --network none --pull=false --tag openclaw-pytest7-eval:3.9 --file evals/local_bench/Dockerfile.pytest7 evals/local_bench
```

模型实跑时，从项目根目录执行下面一行。纯离线校准可删除 `--run`，并换一个输出目录。
每题 600 秒里给收尾和结果发布留 15 秒，模型请求预算为 585 秒。
每题的 `worker_process` 会记录进程退出状态、最终结果是否按时发布和实际发布时间。

```powershell
.\.venv\Scripts\python.exe -m evals.local_bench.repo_pilot --suite docker30 --with-build --run --calibration-timeout 120 --timeout 600 --max-steps 48 --output evals/reports/repo_docker30_baseline_live600
```

### 收尾预留时间对照

启动 Docker 并切换到可访问模型 API 的线路后，在项目根目录运行一行。

```powershell
.\.venv\Scripts\python.exe -m evals.local_bench.repo_pilot --suite docker30 --task psf__requests-5087 --task pytest-dev__pytest-9066 --task pytest-dev__pytest-8365 --with-build --run --timeout 600 --calibration-timeout 120 --max-steps 48 --closeout-reserve 2 15 --output evals/reports/reserve_ab_live01
```

三道题的预留顺序依次为 2→15、15→2、2→15 秒。每题校准一次，两组各自从原始提交开始，模型请求截止点分别为任务开始后 598 秒和 585 秒。单独传一个值可只测该档。

每次判分后会更新 `results.json`。每条记录的 `directory` 指向该次运行的日志。核对时间线时，`agent.requests.first_request_end` 是第一次请求尝试的结束记录，包含成功或失败及其耗时。`completed_request_seconds` 累计所有已结束尝试的耗时，仍在等待时被终止的请求单列在 `in_flight`。`agent.first_write.seconds` 从任务启动计时，缺失表示没有记录到成功写入。`workflow_done` 和 `artifact_passed` 分别记录工作流收尾与隐藏判分结果。六次运行用于排查时延与收尾预留的影响。

### Agent 源码版本对照

在项目根目录运行下列命令。六道题各执行两次，同题相邻，逐题交换先后顺序。每题两组共用原始提交、Docker 镜像、隐藏判分、模型配置和 15 秒收尾预留。输出目录每次选新的。

```powershell
.\.venv\Scripts\python.exe -m evals.local_bench.repo_pilot --suite docker30 --task psf__requests-5087 --task pytest-dev__pytest-8365 --task pytest-dev__pytest-9066 --task pytest-dev__pytest-7490 --task pytest-dev__pytest-7571 --task pallets__flask-4045 --with-build --timeout 600 --calibration-timeout 120 --max-steps 48 --reference-agent evals/reports/agent_reference_23_reconstructed/agent --run --output evals/reports/revision_pair_live01
```

`--reference-agent` 指向参考版本的 Python `agent` 包。示例使用旧 Git 文件对象重建的参考组，文件清单在输入包旁的 `provenance.json`。历史 23/30 报告没有记录源码哈希。程序把两个包分别冻结在本轮的 `versions` 下，worker 启动时检查哈希。其余运行库和评测器取自当前工程。

每题的 `results.json → revision_pairs` 给出两组的模型路由、首次有效写入的请求数及累计请求耗时、工作流和隐藏判分。没有写入时，首次写入指标为空，`completed_request_seconds` 仍给出已结束请求的累计耗时。不同模型路由或无法取得有效测量的配对会单独标记。

### 本机 Python 环境

```bash
# 列候选（按环境汇总）
python -m evals.local_bench.validate --list

# 验证一个环境
python -m evals.local_bench.validate --repo pytest-dev/pytest --version 7.2

# 只验证某几题
python -m evals.local_bench.validate --instance pytest-dev__pytest-10051

# 重建工作树 / 环境
python -m evals.local_bench.validate --repo mwaskom/seaborn --version 0.12 --force
```

结果写到 `evals/local_bench/out/validation.json`，重复跑同一环境时按
instance_id 合并。

### 跑 agent

当前契约的三题试点入口为 `evals.local_bench.repo_pilot`。它从本机已缓存的 Git 提交重新导出原始工作树，并使用已准备的仓库解释器。先运行离线校准，再从可访问模型服务的环境运行真实试点：

```powershell
.\.venv\Scripts\python.exe -m evals.local_bench.repo_pilot --output evals/reports/dev_acceptance/repo_pilot_offline
.\.venv\Scripts\python.exe -m evals.local_bench.repo_pilot --run --output evals/reports/dev_acceptance/repo_pilot_live_01
```

输出目录每次选新的。修复题 Requests 5087、功能题 Flask 4992 使用上游目标用例和回归用例独立判分。工作区里提供任务说明、起始仓库和公开验证入口。新版默认验证 Requests 的 `tests/test_lowlevel.py` 中可离线运行的指定用例和 Flask 的 `tests/test_config.py`。pytest 7490 要求只新增回归测试，由判分器把每个用例放到两个版本上执行。至少一个新增用例须在修复前的测试体失败、修复后通过，修复版上的新增用例都要实际通过。这个任务的本地 agent 收尾只记录新增文件，修复前后的运行由独立判分器负责。

固定每题的工作流类别，用于评估当前契约的执行能力。报告分别保存 agent 完成状态、独立判分、范围违规、请求和 token。校准失败在报告中单列。测试子进程使用仓库解释器、精简环境变量和代理设置。工作区与判分目录的分离由文件工具规则约束，测试代码仍在本地主机进程中执行。

### 项目构建试点

`--with-build` 在 Requests 5087 原题上额外要求构建 Python 包。任务启动时装配 `run_project_command`，模型只传 `{"operation":"build"}`。受信任的配置指定解释器、构建参数、工作目录和时间限制。文件产物仍按原题规则判分，任务完成同时要求当前工作区通过公开验证和构建。

```powershell
.\.venv\Scripts\python.exe -m evals.local_bench.repo_pilot --with-build --output evals/reports/repo_build_offline
.\.venv\Scripts\python.exe -m evals.local_bench.repo_pilot --with-build --run --output evals/reports/repo_build_live
```

离线模式使用参考实现验证工具链，并在报告中记录构建产物和工具定义一致性。带 `--run` 时在新工作区启动模型。

### 配对比较

下列命令在模型可访问时执行。每个配对使用两个新工作区、同一基线提交、相同的单次预算和独立判分规则。两版先后顺序随题目和重复轮次交替。回归集默认三题各跑三对，留出集默认十二题各跑一对。

```powershell
.\.venv\Scripts\python.exe -m evals.local_bench.repo_compare --suite regression --run --output evals/reports/repo_ab_reg01
.\.venv\Scripts\python.exe -m evals.local_bench.repo_compare --suite holdout --run --output evals/reports/repo_ab_hold01
```

省略 `--run` 只校准。中断后可在原命令上追加 `--resume`，沿用同一个输出目录和参数。总报告 `results.json` 会逐次落盘，汇总配对的产物通过、工作流完成、超时、首次成功写入、首次实际验证、工具拦截和请求耗时。未出现写入或验证的样本不进入对应的耗时中位数，报告同时给出观察次数。配置或实际模型路由不匹配的配对单独计数。

`agent_eval.py` 把验证过的实例接进 `run_eval` 的评测主流程：agent 只看到
problem statement，跑完后才应用 `test.patch` 判分。

```bash
# 只列题（不带 --instance/--limit/--all 不会执行）
python evals/local_bench/agent_eval.py --list

# 冒烟：按验证耗时从短到长跑 5 题
python evals/local_bench/agent_eval.py --limit 5

# 指定一题 / 整个仓库 / 全部 117 题
python evals/local_bench/agent_eval.py --instance pytest-dev__pytest-8641
python evals/local_bench/agent_eval.py --repo pallets/flask --limit 4
python evals/local_bench/agent_eval.py --all --shard 1/4 --resume

# 跑一半：按仓库比例分层抽 60 题（固定种子，可复现）
python evals/local_bench/agent_eval.py --sample 60 --shard 1/4 --resume
```

几个必须知道的口径：

- **`--limit N` 不是随机样本**：它取按验证耗时排序的前 N，会系统性偏向
  测试跑得快的仓库。要「跑一半」用 `--sample N`（按仓库比例分层，
  `--seed` 固定，报告里记录抽样口径）；两者不能同时给。
- **单题超时**是 `--timeout`（默认 1800s，含 agent 全部步骤）；**判分测试**
  超时是 `--test-timeout`（默认 600s）。两者不要混。
- **断网**是默认行为（和 `run_eval` 一致），`--allow-network` 才会放行。
- **`--resume`** 按 `--report-dir` 下的 `progress.jsonl` 跳题；换目录等于换一轮，
  不会误跳。
- **测试文件恢复**默认开启：判分前把 agent 改过的 `test.patch` 目标文件恢复
  到 baseline，并记进 `agent_touched_test_files`。关掉它等于允许改尺子。
- **模型锁定**用 `OPENCLAW_LLM_MODEL`，报告 `settings.model` 会记录实际生效值。
  供应商延迟差异极大，换模型前后的通过率不能直接比。
- **独立副本**默认开（`OPENCLAW_ISOLATE_TASKS=0` 可退回共享 `_work`，只用于
  排查链路）。两种布局的实验条件不同，报告里的 `settings.isolate_tasks`
  要一起看。

报告写到 `--report-dir`（默认 `evals/reports/local_bench`），轨迹在
`evals/reports/traces/<run_id>/<instance>.trace.jsonl`，判分明细旁路在
`_work/grader/<instance>/agent_grade.json`。

工作目录 `_work/`（已 gitignore，GB 级）：

```
repos/<name>                 空仓库 + remote，按需 fetch 单个 base_commit
templates/<env_key>          装依赖用的模板工作树
envs/<env_key>               venv（依赖 + requirements.lock.txt）
tasks/<instance>/repo        canonical 工作树（agent 跑独立副本时只读源）
grader/<instance>/           test.patch / meta.json（运行期不落 gold.patch）
```

独立副本不在 `_work` 里，落盘位置见下面「答案隔离」。

## 答案隔离（A + B）

历史轨迹审计（317 条，2026-11-04）发现两类泄漏：9 条读过同批次兄弟题的
工作树，6 条读过 `grader/<instance>/`，其中 sphinx-10353 直接
`cat gold.patch` 抄了官方修复。现在分两层收敛：

**A. 从盘上拿走答案，并给工具加边界闸门**

- `checkout(..., with_gold=False)` 在 agent 运行期只写 `test.patch` /
  `meta.json`，并且**删除**历史运行留下的 `gold.patch`。官方答案只在
  `validate.py` 筛题时出现。
- `OPENCLAW_SANDBOX_ROOT`（由 `apply_agent_env` 设成当前题的工作目录）是
  闸门开关。开着时：
  - 文件工具（read/write/edit/grep/glob）的 `resolve_tool_path` 拒绝
    工作区外的路径；
  - bash 的 `safety.py` 层 -1 检查参数、`--opt=value`、重定向目标和 `cd`
    目标，越界返回 **BLOCKED**（不是 DANGEROUS —— 评测设了
    `OPENCLAW_SAFETY_AUTO_CONFIRM=1`，DANGEROUS 会被自动确认）。
- 闸门是启发式，不是安全边界：`python -c "open('../x')"` 这类内联代码
  仍可能绕过。heredoc 正文也不扫描（那是喂给程序的数据/代码，不是 shell
  参数；实测把 `b"\r\n"` 当路径会误拦正常改写脚本）。所以 trace 审计字段
  `cross_task_repos` / `read_grader_dir` 继续保留，作为事后判据。

**B. 每题一份独立工作副本**

`OPENCLAW_ISOLATE_TASKS=1`（`agent_eval.py` 默认开）时，`make_task` 把
canonical 工作树重置到 baseline，复制到
`<TMP>/sandboxes/<run_id>__<instance>/repo`，agent 只碰这份副本；判分也在
副本里做，`run_tasks` 的 `finally` 在每题结束后删掉它（异常 / 超时同样删）。
目录名带 instance id，审计正则按 `sandboxes/` 一并提取。

副本共享 `grader/`（同 run 内只读）。它带来的是「兄弟题不再相邻」，不是
硬隔离——真要硬隔离得上容器。报告 `settings.isolate_tasks` /
`gold_patch_on_disk` 记录本轮口径；**独立副本和共享 `_work` 的通过率不能
混在一起算**。

清理失败不能中止整批：worker 超时被强杀后，它派生的 pytest 可能还占着
`repo/` 的句柄（Windows WinError 32）。`cleanup()` 会重试 3 次，仍失败就
打印路径并继续；`agent_eval` 启动时会收掉 24h 前的残留副本。

## 已验证的环境

5 个环境共 47 题：**44 题通过三重门，3 题被排除**。被排除的 3 题都不是
「环境没配好」，而是数据或平台本身不成立（见各环境小节）。

| 环境 | 题数 | 通过 | 排除 |
|---|---:|---:|---:|
| pytest 7.2 | 13 | 11 | 2 |
| seaborn 0.12 | 12 | 12 | 0 |
| sphinx 5.0 | 11 | 11 | 0 |
| pylint 2.14 | 7 | 6 | 1 |
| flask 2.3 | 4 | 4 | 0 |

### pytest 7.2 —— 13 题

11 题通过三重门，2 题被刷掉，原因都在数据/平台侧：

| 实例 | 状态 | 原因 |
|---|---|---|
| `pytest-dev__pytest-10371` | `bad_data` | 43 条 P2P 里混进了 `[100%]`、`[`、`[100%]---…`——从 pytest 进度条解析出来的垃圾 |
| `pytest-dev__pytest-10442` | `g1_not_discriminating` | 5 条 F2P 里 2 条是 Unix-only 测试（Windows 上 skip），1 条在 buggy 代码上就能通过；F2P 的性质依赖平台 |

### seaborn 0.12 —— 12 题

12 题全部通过。判分成立的前提是把 2022 年末的科学栈钉死：
`numpy 1.23.5 / pandas 1.4.4 / matplotlib 3.6.3 / scipy 1.9.3 /
statsmodels 0.13.5`（理由见下面第 9 条）。另外 `MPLBACKEND=Agg` 避免
无桌面会话下 pyplot 去开窗口。

### sphinx 5.0 —— 11 题

11 题全部通过。这个环境把几个「看起来是题目坏了」的情况都踩了一遍：

| 实例 | 现象 | 真正原因 |
|---|---|---|
| `sphinx-doc__sphinx-10321` / `10427` | `g3_p2p_broken` | `PASS_TO_PASS` 是空列表，判分器把「没有回归证据」当成了回归（见第 10 条） |
| `sphinx-doc__sphinx-10323` | 门 1 看不到失败 | 目标测试带 `xfail(os.name != 'posix')`：buggy 上 XFAIL、gold 上 XPASS（见第 11 条） |
| `sphinx-doc__sphinx-10504` | buggy 上 F2P 通过 | docutils 0.17 给 `findall` 打了返回列表的补丁，bug 不复现；钉 0.18.1（见第 12 条） |
| `sphinx-doc__sphinx-10435` / `9999` | `g3_p2p_broken` | `test_latex_images` 必须联网下载 python.org 的图片，死端口代理让它失败（见第 8 条） |

装依赖必须用 `environment_setup_commit`（第 7 条），并且这 11 道题的
测试跑得慢（单题 150~250s），主要花在构建 HTML/LaTeX 文档上。

### pylint 2.14 —— 7 题

6 题通过；`pylint-dev__pylint-6526` 判为 `bad_nodes`：

| 实例 | 状态 | 原因 |
|---|---|---|
| `pylint-dev__pylint-6526` | `bad_nodes` | F2P 是 `test__get_pdata_path_nix[...]`，Windows 上这组参数化节点根本不存在（测试代码里按平台生成 nix/win 两套 id）。不是坏数据，是平台不适用 |

这个环境还必须按 `environment_setup_commit` 装（见第 7 条），并且
`pytest-benchmark` 要升到 4.x：3.4.1 在 pytest 的一个内部接口上调用
`py.io`，pytest 7.x 已经删掉，直接 INTERNALERROR。

### flask 2.3 —— 4 题

4 题全部通过，但**必须用 Python 3.11**（见第 13 条）。3.12 会因为
`pkgutil.get_loader` 的弃用警告让 `test_blueprints.py` 的 57 个测试集体
ERROR；3.9/3.10 又没有 `tomllib`，`flask-4992` 的 F2P 直接 skip。

## 踩过的坑（都是「看起来像题目坏了，其实是环境」）

1. **arrow 是 IPC stream 不是 file** —— `ipc.open_file` 报
   "Not an Arrow file"，要用 `ipc.open_stream(...).read_all()`。
2. **`git apply` 输出 "Skipped patch" 却 exit 0** —— 工作树在 OpenClaw 仓库
   内部，git 把补丁路径解析到了父仓库根目录。必须让沙箱自己是一个 git 仓库。
3. **参数化节点 id 被截断** —— 数据集里有
   `test_setup_inheritance_skipping[test_setup_skip.py-1`（少了 `]`），直接传给
   pytest 会 exit 4。官方评测脚本也是按文件跑再从日志找测试名；这里对齐官方
   口径，按文件跑 + 前缀匹配。
4. **skip 没有节点 id** —— `-rA` 对 skip 输出的是
   `SKIPPED [1] file:line: 原因`，匹配不上期望节点。对剩下来的节点逐个
   probe 一次兜底。
5. **依赖没钉住** —— pytest 7.2 允许 `pluggy<2.0`，pip 装了 1.6.0，old-style
   hookwrapper 的行为变了，`test_no_conftest` 从 USAGE_ERROR 变成
   INTERNAL_ERROR。钉 `pluggy==1.0.0` 后通过。
6. **生成的版本文件** —— `_pytest._version` 由 setuptools_scm 在安装时生成；
   用 PYTHONPATH 跑源码时不存在，需要补 `version` 和 `version_tuple` 两个值
   （只补前者会走 ImportError 分支变成 `"unknown"`）。
7. **装依赖的 commit 不是 base_commit** —— SWE-bench 官方建镜像用的是
   实例里的 `environment_setup_commit`。有些 PR 的 base 早于「依赖补全」
   的那个提交：pylint 2.14 的代码已经 `import tomlkit`，但 base 的
   `setup.cfg` 还没写进 `install_requires`，按 base 装出来的环境一 import
   就崩，7 道题全被判成 `bad_nodes`。`envs.py` 现在按 env commit 装，
   并把 commit 记进 `env.json`，换 commit 会强制重建。
8. **断网要「快速失败」，但不能一刀切** —— 只把网络当成不可用不够。
   网络半通时 seaborn 的 `load_dataset` 会卡在没有超时的 socket 上，把
   整次文件运行拖满 300s；把 `HTTP(S)_PROXY` 指向 `127.0.0.1:9` 让外部
   请求立刻 connection refused，测试才会按既有逻辑 skip。localhost 走
   NO_PROXY，不影响本地服务器。但 sphinx 的 `test_latex_images` 是**真的
   要联网**：它从 python.org 下载图片再检查 `.tex` 里的
   `\sphinxincludegraphics`，断网时 `sphinx-10435` / `9999` 会被门 3
   误判成回归。所以 `runner.py` 里有 `NETWORK_REPOS`，对这些仓库不注入
   死端口代理。
9. **F2P 的性质依赖依赖版本** —— seaborn-2389 的 bug 是
   `Categorical.fillna("white")` 在没有缺失值时也校验 categories。pandas
   1.4 会抛 TypeError，**1.5 起没有 NA 就直接返回**。用 pandas 1.5.3 跑，
   buggy 代码也能通过，题目直接失去区分性。钉依赖不是「让环境稳定」的
   可选项，而是判分成立的前提。
10. **空 P2P 列表** —— sphinx-10321 / 10427 的 `PASS_TO_PASS` 是空列表。
    `all_passed` 一类的判断对空集合返回 False，会把「没有回归证据」误判成
    「P2P 坏了」。门 3 的语义是「有 P2P 才检查」，`_judge` 里必须先看
    `p2p.expected`。
11. **XFAIL / XPASS 不是 PASS 也不是 FAIL** —— sphinx 的测试里有
    `@pytest.mark.xfail(os.name != 'posix')`。在 Windows 上，buggy 代码
    让目标测试 **XFAIL**（测试体失败，符合标记）、gold 让它 **XPASS**
    （测试体通过，标记过时）。判分口径：
    - 门 1：XFAIL 算「没通过」，可以作为区分性证据；
    - 门 2：XPASS 算「通过」，说明修复生效；
    - 门 3：XFAIL / SKIPPED 都算「没有回归证据」，只有 FAILED/ERROR 才是回归。
    按字面「必须 PASSED」会把 sphinx-10323 这种题误杀。
12. **docutils 0.17 给 `findall` 打了兼容补丁** —— sphinx 5.0 在
    `sphinx/util/docutils.py` 里对 docutils<0.18 做了
    `findall = iter(self.traverse(...))`。0.17 的 `traverse` 返回列表，
    迭代时往树里插节点不会出事；0.18 原生的 `findall` 才是惰性生成器。
    sphinx-10504 的 bug（`KeyboardTransform` 边遍历 `:kbd:` 节点边插入，
    触发 IndexError）只有 docutils ≥0.18 才复现。钉 0.17.1 时 buggy 代码
    也能通过，题目失去区分性——这是「依赖版本决定 F2P 是否成立」的第二个实例。
13. **Python 小版本也会改变判分** —— flask 2.3 必须 3.11：
    - 3.12 把 `pkgutil.get_loader` 标成 DeprecationWarning，而 flask 的
      `setup.cfg` 是 `filterwarnings = error`，`test_blueprints.py` 里
      57 个测试在 buggy 和 gold 上都是 ERROR；
    - 3.9/3.10 没有 `tomllib`，`test_config_from_file_toml` 被
      `importorskip` 跳过，flask-4992 失去区分性；
    - 官方 SWE-bench 镜像的基础就是 `Miniconda3-py311`。
    解释器版本和依赖版本一样，是判分环境的一部分。
14. **`--force` 删不掉只读文件** —— Windows 上 git 生成的
    `.git/objects/pack/*.idx|*.pack` 和 venv 里的 exe 都是只读的，
    `shutil.rmtree` 直接 WinError 5。实测重建 sphinx 环境时 11 道题全被判成
    error。`fetch.rmtree_force` 会在失败项上摘掉只读位再重试。

## 新增一个仓库要改什么

1. `data.py` 的 `MIN_VERSION` / `CLONE_NAME` / `PACKAGE_ROOT`（src 布局还是扁平）
2. `data.py` 的 `INSTALL_EXTRAS`（测试依赖是否在 `[test]` extra 里）
3. `envs.py` 的 `PINS`：按该版本发布前后的依赖版本钉住科学栈 / Web 栈。
   不钉的话 pip 会装到几年后的版本，弃用警告和 API 移除会让整套测试成片失败。
4. 如果有构建时生成的文件（如 pytest 的 `_version.py`），在
   `fetch.py::_bootstrap` 里补。
5. 如果 F2P 依赖 Python 标准库的小版本（`tomllib` 之类），在
   `envs.py::PYTHON_TAG` 指定解释器，并把路径登记到 `_PY_PATHS`；临时换
   解释器也可以用 `OPENCLAW_BENCH_PYTHON` 覆盖。换了 tag 后旧 venv 会
   按 `env.json` 里记录的值自动重建。

## 已知边界

- **不是硬隔离**：A+B 把已知的两条路径（gold.patch 在盘上、兄弟题相邻）堵上
  了，但仍然是同一文件系统上的启发式闸门。`python -c` / 自建脚本可以绕过
  路径检查，Docker 才能给到真正的边界。报告 meta 里的
  `cross_task_repos` / `read_grader_dir` 是轨迹审计结果：非空就说明这道题
  被污染了，通过率不能算数。
- **平台相关**：F2P 的性质依赖平台。Unix-only 的测试在 Windows 上 skip，
  会让部分题失去区分性——这些题被正确排除，而不是「修好」。
- **只覆盖 pytest 系运行器**。其它测试框架（nose、unittest 发现差异）需要
  扩展 `runner.py`。
