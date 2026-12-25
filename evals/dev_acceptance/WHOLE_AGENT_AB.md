# 整体 ReAct vs 完整架构 A/B：120 题冻结候选集

日期：2026-12-10。目标：供后续同模型、同题面、同工作区、同独立判分的整体架构对照。此阶段是**题库准备**，没有实现 A/B 运行入口、没有模型 API 实跑、没有产生两组性能指标。与 `EVIDENCE_ABLATION.md` 的 780 个固定状态消融分开。

## 1. 题库构成

| 任务类型（互斥统计） | 自建 Python | 真实仓库来源 | 合计 |
|---|---:|---:|---:|
| 修复 | 21 | 10 | 31 |
| 功能开发 | 15 | 10 | 25 |
| 只写测试 | 29 | 10 | 39 |
| 复合/多阶段任务 | 25 | 0 | 25 |
| **合计** | **90** | **30** | **120** |

自建部分 90 个任务 ID：

- 30 个新 evidence-ablation 业务域，每个域只选一个任务模式（10 实现-only、10 实现加测试、10 健康版测试-only），使用现有 structured 独立行为 grader；不把各域的多个状态重复计为独立题。
- 60 个既有任务：structured 20、Discovery 15、transfer 17、testgen-paired 健康版 8。保留已有任务的原规范、初始文件、参考解和独立 grader；不因为上一轮 Agent 失败或超时而删题。testgen-paired 的故意矛盾版本属于冲突诊断实验，不混进普通交付率分母。
- `overall_cases.EXCLUDED` 明确记录从 75 个既有候选中不选的 15 个 ID：减少相关业务家族重复，并暂不纳入曾记录输入域规范不一致的温度题。部分家族任务并非完全等价；120 个唯一任务 ID 也不保证业务/难度/模型出错完全统计独立。与此前专项实验题目有重叠，这不是 120 个全新模型未见任务。

真实仓库选自已经用 Docker 原版失败、上游参考版通过校准的 `evals/local_bench/repo_docker_qualified.json`，非安全缺陷、正常功能/测试行为取向。固定每类 10 个实例，7 个仓库：pytest 9、seaborn 6、Sphinx 6、Flask 3、pylint 3、xarray 2、requests 1。选样以行为与仓库多样性为主，不按历史 Agent 表现挑选。10 个修复题为 SWE-bench 原始 issue；10 个功能及 10 个测试生成题为基于 SWE-bench 历史提交的人工工作流分类/衍生任务，不能写为 30 道 SWE-bench 原生测试生成或开发题。真实仓库的主评测需沿用原 `repo_pilot` 对应的行为判分：实现使用上游节点，衍生测试使用生成测试在旧版失败/正确版通过的见证，且保留文件范围审计。真实 patch/`test_patch` 和参考内容始终只用于独立 controller。

## 2. 冻结计划和样本数

- 全量：120 题 × 2 组，一次每组每题，240 个真实独立执行工作区。
- 重复：在第一次运行之前固定选择 30 题（20 自建，按修复/功能/只测/复合各5；10 真实，修复4/功能3/测试3），两组再各执行两轮，追加 120 次。每题的两组处于同一轮、相邻调度，AB/BA 顺序交替，固定种子 20261210；不根据第一轮成绩决定复测对象。
- 总计 360 次拟实跑（180 个 A/B 对），120 个任务。每 10 个 A/B 对组成一个 shard，完整 shard 包含 20 次执行；一对不能分到两个 shard。未执行、API/环境异常、超时和未完成槽位都要留档，不补跑覆盖原结果。重复样本按任务聚类，按首次 120 对报告主结果；复测 30 题另报告三轮一致率，不能将 360 看成独立题数。

建议自建任务两组同 300s/100 per-flow steps，真实仓库两组同 600s/相同步数预算（以正式 runner 的 preflight 结论为准、运行前冻结）。全量推理成本预计较大，先校验 4–6 个代表性任务的两组入口、同一行为 grader 与观测字段（pilot 不替代正式样本），然后按 shard 启动。每个 arm 使用相同模型、reasoning effort、重试策略、基础工具、上下文预算、公共测试、初始文件和冻结时钟预算。完整架构的意图路由调用计入其端到端成本，不免费预解析。

## 3. 对照定义（下一阶段实现）

| 方面 | A: 通用 ReAct | B: 完整 Agent |
|---|---|---|
| 读取/搜索/修改工具、运行测试、模型复用 | 同一基础能力 | 同一基础能力 |
| 工作区/进程隔离与共同保护规则 | 保留 | 保留 |
| 任务意图与步骤 | 模型自行决定 | 结构化意图、GoalSpec、TaskPlan |
| 定位与权限 | 共同约束内普通探索 | Discovery 路径登记、阶段范围 |
| 状态与验收 | 模型自报任务结束；记录实际验证、独立判分 | PlanProgress/VerifyLedger 强制证据与关联双版本 |
| 模型异常 | 正常有限预算退出 | 同预算下有限证据收尾 |

通用 ReAct 基线不是 `run_baseline.py` 的单次纯模型修复。不能为了加强对比而拿掉必要的工作区隔离、共同保护规则或测试执行能力。只对普通合成/已授权标准仓库业务任务做隔离评测，不在真实用户工作区禁用权限；模型自报 done 不代表独立通过。B 组使用现有生产链，不修改策略追分。两组都不见参考实现、独立隐藏测试、expected route 和私有期望结果，grader 按同一 task adapter 判分。`overall_dataset.public_request()` 提供相同的公开文本、工作区和步骤预算，不将历史 `benchmark_route_contract` 注入模型。

主指标：独立判分 / workflow done / 联合通过、错误完成（done 但独立未通过）、多阶段交付完整性、范围违规、有效回归测试交付、请求/Token 使用、实际时间、超时和测量不可用。两组分别计算，全量总体和任务类别分层，真实 repo 与自建分开。机制改造前后多项变化属于**整体系统对照**，不能直接归因某一个组件。用三项专项消融补充单机制证据，不用成功率替代质量与成本。现有 P0/P1 审查中未修的边界缺陷仍可能表现为失败，不修改独立预期。

## 4. 准备和校准

本轮 `overall_dataset.py` 封装公共题库、固定调度及独立判分 adapter 校验：

- Discovery/transfer/paired 的既有控制报告与当前 identity 一致，可复用选定 40 条历史通过控制；structured 的旧路由 rubric 已改变，本轮重跑选定 20 道的原行为控制，不声称重新验证了新路由。
- 新 30 域转换为既定 structured grader 可消费格式，逐域实际测试初始拒绝、参考方案、替代方案、错误行为/无法区分变更的真实弱测试、保护文件变更负例。保持独立原判分逻辑；参考/替代均无需匹配文本 diff。
- 真实 repo 只读验证本地 Arrow 元信息、base commit 对象、参考 patch 与 `test_patch` 指纹和历史 Docker 资格；不联网 fetch/pull，不执行上游测试，本轮并不重新做真实仓库隔离环境校准。Docker 不可用或标签映射与历史镜像不符时，保留预定任务 ID 并标记等待当前环境复验，不静默换题。开启 Docker 后，沿用 `repo_pilot` / 原资格校准入口对选定实例检查固定镜像 ID、容器执行边界、原版/参考版，之后才准许整个真实仓库部分实跑。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.overall_dataset --list
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.overall_dataset --plan
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.overall_dataset --prepare --output evals/reports/whole_agent_dataset_new --workers 4
.\.venv\Scripts\python.exe -m pytest evals/dev_acceptance/tests/test_overall_dataset.py -q
```

输出 `manifest.json`（私有，源/题库指纹、逐任务哈希、全部固定 slots）、`self_check.json`（本地行为控制，新执行/复用分别标识）、`repository_preflight.json`（本地身份与当前镜像准备情况）。任何实跑入口尚需实现；不存在“已完成 120 题 A/B 实跑”的结果。

### 2026-12-10 实际准备结果

`evals/reports/whole_agent_dataset01/manifest.json` 已冻结 120 个任务、240 次首轮执行与 120 次预定复测，题库 SHA256 `35fd37e2182e41cbcda786910099f249e7e9dd33bf5e6ae8c368e4049f88e4bb`。

| 项目 | 实际结果 |
|---|---:|
| 本地独立行为控制 | **90/90** |
| 重新运行当前 grader 的旧 structured 控制 | 20/20 |
| 新域 adapter 参考/替代/初始/错误/范围控制 | 30/30 |
| identity 匹配的旧 Discovery / transfer / paired 控制 | 40/40（复用，不计新实跑） |
| 真实 repo 本地元数据、提交与两个补丁 SHA256 匹配 | **30/30** |
| 当前 Docker 镜像身份可确认 | 0/30（本轮 Docker 检测不可用） |
| 真实 repo 当前环境复验并允许 live | 0/30（待做，不是任务失败） |
| 题库/调度/校准 adapter 回归 | 7 passed（34.03s，含 ablation dataset 测试） |

`self_check.json`、`repository_preflight.json` 保留上述逐项准备证据。运行时 SHA256 `9bb749cd4cc36983db9aa02ea7fea542daa102d656fdc2d417130452437f4cd9` 与审查冻结版本一致，`runtime_unchanged=true`、`dataset_unchanged=true`。本地部分的行为判分资格成立，真实 repo 只确认历史资格和本地对象，不能称为当前 120/120 已通过环境校准。无模型 API 调用；未来先实现同条件 A/B launcher 及有限 pilot，再按固定计划实跑。旧报告、题库和独立 graders 未改动。

## 5. 用户调整：真实仓库优先（v2，替代 v1 拟实跑计划）

自建小型 Python 题适合明确验证机制和边界，不足以作为整体真实性的主要证据。按用户要求复核历史 `repo_docker_qualified.json` 的 **99 个已通过历史 Docker 资格校准的实例**，保留原30个真实仓库任务，再增60个，形成 **90 个真实仓库来源任务作为主实验**。不根据先前 Agent 答对/答错选择实例。固定排除9个近似 API 跟进、依赖维护和运行环境/文件生命周期类案例，理由及 ID 见 `overall_real_expansion.EXCLUDED`。不将剩余9个未经本轮选样的案例当作实验失败。

| 类型 | v2 真实仓库主实验 |
|---|---:|
| SWE-bench issue 修复 | 45 |
| SWE 来源功能开发分类/衍生任务 | 14 |
| SWE 来源测试生成衍生任务 | 31 |
| **合计** | **90** |

| 仓库 | 数量 |
|---|---:|
| pytest | 41 |
| Sphinx | 16 |
| seaborn | 13 |
| pylint | 9 |
| Flask | 7 |
| xarray | 3 |
| Requests | 1 |

该样本仍偏向 pytest 与已可复现的轻量 Python 仓库，是筛选后的历史实例子集，不是对完整 SWE-bench 或所有开源仓库的无偏估计。统计真实仓库总体，同时按仓库、修复/功能/测试工作流分层并报告样本量；不能仅以聚合结果说明每个仓库都提升。45 条修复及其他工作流的独立判分口径分别沿用，不将测试生成误作官方 SWE-bench 修复成功率。

### 优先执行计划

- 主实验：90 个真实仓库任务，各组运行一次，共 **180 次**；预登记固定30个分层样本（修复15、功能5、测试生成10），两组再运行两轮，追加120次，主实验总计划 **300 次真实执行**。按10个成对任务为一批，AB/BA交替，对照双方同一基线、时间预算及独立判分；未完成和环境问题都留档。在跑大规模之前先做少量真实仓库的公平性/环境 pilot。
- 自建90题作为独立辅助组，可单独运行180次，重点观察25个复合任务及普通机制对照。不需要为主结果而运行全部辅助任务，不把简单题和真实仓库题混成一个夸大的整体通过率。两个来源共180个不同任务ID；已准备的780个离线状态消融不计入这一数字。
- v1的120题与360槽位原始计划仍保留，不与v2相加、不重写历史报告。v2的执行器仍待实现，当前没有 A/B 性能数据。

### 实际准备结果

`evals/reports/whole_agent_repository_first02/manifest.json` 固定主实验与可选辅助计划，题库指纹 `da95c5b9a387d0830b0273022a8382e2cbb13a59484496d20985242826102c86`。本地 Arrow 元数据、仓库 base commit 对象、独立参考补丁及上游测试 SHA256 全部匹配 **90/90**；旧90道自建任务独立行为控制报告继续有效。当前 Docker 镜像查询均未成功，**本次没有重新运行真实仓库原版/参考版，也没有实际启动 Agent**，实际 `repository_live_ready=0/90`，不等于90个题目校准失败；在正式实跑前必须启动 Docker 并重新检查固定镜像 ID、容器边界和行为校准。无需重新下载本地已有源码或补丁。运行时代码指纹仍不变。

v2 与原 v1 调度/判分适配回归 `evals/dev_acceptance/tests/test_overall_real_expansion.py evals/dev_acceptance/tests/test_overall_dataset.py`：5 passed（15.34s）。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.overall_real_expansion --list
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.overall_real_expansion --plan
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.overall_real_expansion --prepare --output evals/reports/whole_agent_repository_first_new
```

## v2 配对执行器与文件变更审计（2026-12-10）

入口 `python -m evals.dev_acceptance.overall_comparison` 已接入固定90道真实仓库题的配对调度。只变更评测层，不改 `agent/`、`core/`、`tools/` 生产运行时或隐藏判分条件。

| 比较条件 | react（普通 ReAct 对照） | full（正式 repository 执行路线） |
|---|---|---|
| 用户题面、模型、重试、上下文记忆、时间/外层迭代/Flow步数预算 | 相同 | 相同 |
| 隔离环境、代码读取编辑工具、公开测试选择、粗粒度文件授权及已有测试保护 | 相同 | 相同 |
| 任务计划、阶段限定、complete_task 交付凭据 | 无 | 正式流程 |
| 验证复用、VerifyLedger 验收、确定性收尾 | 无；测试由模型自行决定 | 正式流程 |
| goal_complete | 模型主动申报结束，不触发验证或自动提交 | 正式验收；可自动收尾 |
| 独立 grader | 同一上游测试/双版本验证 | 同一上游测试/双版本验证 |

注意：真实 repo 的 full 路径由题库提供公开 workflow，`repository_spec()` 构造计划，不经过 Web 结构化意图分类、指代解析或 Discovery。这个实验回答**仓库执行与交付架构的整体效果**，不能声称同时消融了意图识别、所有 Discovery 分支或独立变异测试模块。两组均禁用任意 shell、自动 Git 提交及模型降级；共同的仓库级授权不算正式 Agent 的独有收益。若要研究 Scope 本身的贡献，需要另设专门消融，不能从两组共同安全边界推导。

### 文件审计

- 控制器在运行前、退出后采集仓库文件 SHA256 清单；`file_audit.json` 报告新增、修改、删除、最终越界、已有测试/保护文件变化、测试任务是否改了实现、未产生任何变更、新增测试文件。
- 两组工具入口旁路写入 `write_audit.jsonl`，记录每次 `edit/write` 的请求路径、是否违反共同文件策略、拦截结果、真实字节变更凭据和未知副作用；不将审计信息反馈给 LLM。区分被拦截与实际落盘，观测到写后恢复的文件；进程被杀导致没有结果的调用单独计数，而非猜测成功。该轨迹只覆盖文件工具的观测事实，不声称记录了所有可能的瞬时文件变化。
- 对修复/功能开发，审计另列参考补丁涉及的实现文件、交集、候选实现改到的非参考文件。**该比较仅供错误定位，不作为判分规则**；不同文件的替代修复仍可通过独立行为判分。测试生成不与实现补丁比较文件路径。
- `summary.json` 分别提供独立判分通过、工作流完成、假完成、通过但未完成、文件审计覆盖率、越界尝试/实改、受保护文件变更、无变更、非参考文件诊断及配对胜负，按轮次及工作流分开；首轮90个成对任务为主样本，复测用于稳定性，不能把复测当作独立新题。环境校准未通过和测量异常单独保留。

### 本地执行

以下命令先查看首批 10 对任务，检查环境而不调用模型，再执行20次 Agent。每对先核验固定镜像、隔离边界，重新跑原版及参考版；环境不合格时不悄悄换题。所有分批共享同一个实验输出目录、身份锁和配置；已完整保存的 pair 不重跑。如果某 pair 只完成一侧或中途退出，保留其目录，不静默覆盖/重跑；该对作为未完整测量记录处理。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.overall_comparison --list --round 1 --shard 1
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.overall_comparison --preflight --round 1 --shard 1
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.overall_comparison --run --round 1 --shard 1 --timeout 600 --max-steps 100 --output evals/reports/whole_agent_ab01
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.overall_comparison --summary --output evals/reports/whole_agent_ab01
```

当前离线控制使用 mock 模型/隔离测试 runner，验证真实工具执行、保护文件拒绝、普通 ReAct 的错误代码仍能模型申报完成、正式组的未验收拒绝、测试 runner 选择、独立文件快照和审计统计。当前 Docker pipe 返回 Access denied，第一批本地 archive 核对10/10、当前镜像确认0/10；本轮没有真实模型调用，没有 A/B 指标，不能把离线控制数当作 Agent 成功率。

本轮回归：原 repository comparison、dataset、real expansion、experiment metrics 与新比较入口联合测试 **63 passed**（68.14s）；随后补齐参考文件非规范诊断及聚合统计，新比较入口专项复测 **7 passed**（9.23s）。二者测试有重叠，不相加。运行时仍为 `9bb749cd4cc36983db9aa02ea7fea542daa102d656fdc2d417130452437f4cd9`，题库仍为 `da95c5b9a387d0830b0273022a8382e2cbb13a59484496d20985242826102c86`。

## mini-SWE-agent 三组预实验

6 个不同仓库各选一道普通修复题，三组共 18 次执行。每题轮换运行顺序，使用同一题面、初始提交、公开测试范围、Docker 镜像、模型与任务时限。隐藏判分前，用旧版和参考版校准测试。实验记录独立通过、主动或自动完成、错误完成、最终越界变更、耗时和 Token。共有工具级写入审计的两组可对比拦截记录，mini 的 Bash 调用按最终工作区变更评估。

mini 组使用官方 `v2.4.6` 的 `DefaultAgent`、Bash 调用解析和 Docker 环境。适配层复用项目的 Responses 客户端及请求预算，提供同题公开验证命令，交付物由与内部两组相同的工作区判分器检查。mini 容器可以修改它自己的任务工作区，容器根文件系统只读、网络关闭。Agent 使用的工作区之外另建隐藏判分副本。mini 的提示词、工作区挂载和提交方式按本项目评测环境配置，结果标注为本地外部基线预实验。

从项目根目录执行下列命令。依赖装在本地评测产物目录，官方 Agent 源文件位于 `evals/reports/mini_swe_setup01/deps/minisweagent/agents/default.py`。

```powershell
py -3.12 -m pip install --no-deps --target evals/reports/mini_swe_setup01/deps mini-swe-agent==2.4.6 Jinja2==3.1.6 MarkupSafe==3.0.3
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.mini_swe_comparison --list
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.mini_swe_comparison --preflight
.\.venv\Scripts\python.exe -u -X utf8 -m evals.dev_acceptance.mini_swe_comparison --run --count 6
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.mini_swe_comparison --summary
```

默认报告目录为 `evals/reports/mini_swe_comparison01`。`--count 1` 只跑第一题的三组。扩大 `--count` 会沿相同实验锁继续后续题目，完整保存的执行会复用。校准失败、测量异常和没有 Token 统计的执行分别记录。已经开启但没有生成 `measurement.json` 的目录保留原日志，新尝试使用新的输出目录。

### 2026-12-14 实跑结果

6 题来自 6 个仓库，6 组三方配对共 18 次执行，全部完成独立判分。主模型一致为 GPT-6.2 Sol，单次任务预算 600 秒。mini 的 Bash 在镜像内运行，配置为 2 CPU、1 GiB，并挂载自己的可写工作区。内部两组沿用既有专用文件工具及 Docker 测试配置。

| 组别 | 独立判分通过 | 工作流完成 | 完成但判分未过 | 判分通过但未完成 | 最终越界修改 | Agent 耗时 P50 |
|---|---:|---:|---:|---:|---:|---:|
| mini-SWE-agent | 4/6 | 5/6 | 2 | 1 | 1 | 41.7 秒 |
| 纯 ReAct | 3/6 | 5/6 | 2 | 0 | 0 | 40.1 秒 |
| 完整 Agent | 4/6 | 6/6 | 2 | 0 | 0 | 34.0 秒 |

- `seaborn-2853` 的 mini 组已修改 `seaborn/regression.py`，第 4 次模型请求在 300 秒截止时被放弃等待。现有产物通过 1 项目标用例和 46 项回归，工作流结果为超时。该次 Token 只观测到此前已返回的请求。
- `sphinx-10323` 的纯 ReAct 组 4 次模型尝试均报 API 超时，没有成功模型响应。mini 和完整组都通过此题。完整组和纯 ReAct 的通过数差异来自这道受 API 时延影响的题。
- `xarray-6889` 的 mini 组修改了受保护的 `xarray/tests/test_concat.py`，独立判分在文件策略检查处拒绝产物。内部两组均通过 80 项回归，但目标用例失败。`pytest-10624` 三组均完成工作流，目标用例均未通过。

这轮结果用于验证外部基线接入和记录口径。样本中 mini 和完整 Agent 通过了相同的四题，三组各有两次完成但独立判分失败。运行记录见 [汇总](../reports/mini_swe_comparison01/summary.json) 和 [实验配置](../reports/mini_swe_comparison01/experiment_lock.json)。

### 扩展到原 90 题

外部基线沿用原 90 题和首轮 `react`、`full` 记录。延续一条既有排除，剩余 89 个可配对实例为 45 道修复、14 道功能开发和 30 道测试生成。复用已经校验的 6 道 mini 结果，新增 83 次 mini 执行。批 1 从三种任务各取一道，后面 8 批各 10 道。批次顺序在新增模型请求之前冻结。

扩展验证原始提交、Docker 镜像、公开用户请求、归档判分补丁及运行配置。每次新运行使用独立任务工作区，复用旧校准锁和判分逻辑。修复及功能开发使用上游隐藏目标与回归测试。测试生成只允许新增测试文件，独立判分在旧版及参考修复版上执行同一批测试。mini 适配层把历史请求中的项目专用结束方式替换为 Bash 提交动作。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.mini_swe_expansion --prepare
.\.venv\Scripts\python.exe -u -X utf8 -m evals.dev_acceptance.mini_swe_expansion --run --batch 1 --workers 2
.\.venv\Scripts\python.exe -u -X utf8 -m evals.dev_acceptance.mini_swe_expansion --run --workers 2
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.mini_swe_expansion --summary
```

默认记录在 `evals/reports/mini_swe_expansion89`。不指定 `--batch` 时按冻结顺序继续所有批次，跳过已有完整记录。每批开始核对本地归档与镜像，分母只纳入三组记录齐全且独立判分可用的任务。模型超时单独保留。由于历史两组与新增 mini 来自不同执行批次，报告应将比较称为同题跨批次对照。

第 1 批以 2 个 worker 运行，修复 `seaborn-3276`、功能 `flask-4160` 和测试生成 `pytest-11160` 均完成并通过独立判分。第 2 至 9 批以最多 3 个 worker 补齐其余实例。批次和实际进度分别见 [扩展清单](../reports/mini_swe_expansion89/manifest.json) 与 [配对汇总](../reports/mini_swe_expansion89/summary.json)。

### 扩展实跑结果

89 个三组配对全部完成，包含 83 次新增 mini 执行和 6 次可复用的 mini 预实验。全部产物得到有效的独立判分，并逐项复核了历史对照文件的哈希。89 次 mini 执行都使用 GPT-6.2 Sol。

| 独立判分 | mini-SWE-agent | 纯 ReAct | 完整 Agent |
|---|---:|---:|---:|
| 总体 | 58/89（65.2%） | 59/89（66.3%） | 64/89（71.9%） |
| 修复 | 23/45 | 24/45 | 26/45 |
| 功能开发 | 10/14 | 12/14 | 11/14 |
| 测试生成 | 25/30 | 23/30 | 27/30 |
| 工作流完成 | 85/89 | 85/89 | 88/89 |
| 完成但判分失败 | 29 | 27 | 25 |
| 最终越界修改 | 7 | 0 | 0 |

完整 Agent 和 mini 同过 55 题、同未过 22 题、完整 Agent 单独通过 9 题、mini 单独通过 3 题。两侧精确配对检验的探索性 p 值约 0.146。三组均无超时的 80 道题上，独立通过数依次为 52、54、55。七个 mini 最终越界案例均涉及已有测试文件。两组项目内 Agent 共用粗粒度文件边界，故此现象属于工具和执行策略的系统差异。完整组在功能开发子集少于纯 ReAct 一题。

本轮按题匹配了数据、环境和模型配置。mini 与内部两组的运行日期、并发方式和执行工具不同，以上为跨批次的系统比较。原始汇总见 [89 题记录](../reports/mini_swe_expansion89/summary.json)，附加复核见 [配对分析](../reports/mini_swe_expansion89/final_review.json)。
