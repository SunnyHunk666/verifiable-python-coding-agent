# 评测协议与结果

> 本文是 `README.md` 中所有数字的口径来源。**先读第 0 节的读数规则，再引用任何数字。**
> 聚合结果摘录在 [`docs/results/`](results/README.md)；原始逐题报告、worker 日志、轨迹、隐藏测试、参考补丁与上游仓库副本不随仓库发布。

## 0. 读数规则

1. **分母不能相加**：真实仓库 A/B、受控离线消融、意图路由、Discovery 专项、测试生成配对是**不同实验**，各自的 n 与分母独立报告；本文不提供「总通过率」。
2. **受控消融不是任务通过率**：780 / 750 个状态来自 30 个自建业务域（每个域 10/7/9 个状态），测的是**机制在构造状态下的决策**，0 次模型 API；不是 780 道独立题，也不是真实仓库。
3. **失败留在分母**：超时、API 错误、判分失败、policy 排除都单独记录并说明；不补跑替换、不删题。
4. **方向一致 ≠ 显著**：90 题 A/B 的配对精确 p≈0.30；mini 对照 p≈0.146；149 对合并的 p≈0.052 只是探索性（重复轮次相关）。本文不使用「显著提升」「超过 mini-SWE / Claude Code」「SWE-bench 通过率」。
5. **历史阶段只作背景**：2026-10 的 58 题单文件任务与旧 OpenClaw 阶段已被当前口径取代，相关数字不与本文混用（见 §7）。

## 1. 共同设置

| 项 | 真实仓库 A/B（90 题） | 开发验收 / Discovery / 测试生成配对 | 受控消融 P0–P3 |
|---|---|---|---|
| 模型 | `gpt-6.2-sol`（OpenAI Responses API） | `gpt-6.2-sol` | 无模型 API（真实工具 + 真实 pytest） |
| 时间预算 | 600s / 题；100 max steps/flow；8 iterations | 300s / 题；100 max steps；默认 8 iterations | 离线，无墙钟预算；单状态 600s 上限 |
| 隔离 | 测试/判分在只读 Docker 容器（`--read-only`、`--network none`、`--cap-drop ALL`、工作区只读挂载）；隐藏判分在独立副本；Agent 通过文件工具改工作区副本 | 每题独立工作区 + 独立子进程；`python -m pytest` 判分 | 每状态独立临时 Git 工作区；按域独立子进程 |
| 对照 | 纯 ReAct（同一基础工具/隔离/预算/判分） vs 完整架构 | 无 A/B；基线/最终版本、正常/冲突成对 | 影子控制 A vs 正式生产路径 B（同一状态/证据） |
| 判分 | 上游隐藏测试 / 参考版见证；实现与测试工作流分别判分；文件范围审计 | 独立行为 grader；测试生成要求旧版失败 + 正确版/等价版通过 + 杀死非等价变异 | 预登记状态标签 + 真实 `goal_complete` / `PlanProgress` / pytest 结果 |
| 日期 | 2026-12-10 ~ 12-14 | 2026-12-09 ~ 12-11 | 2026-12-11 |
| 聚合结果 | `docs/results/whole_agent_ab01_*` | `docs/DISCOVERY_P1_EXPERIMENT.md`、`TESTGEN_PAIRED.md`、`docs/results/web_intent_closeout01_overall.json` | `docs/results/*_ablation_*_final_review.json` |

真实仓库任务的具体命令、预注册与执行记录见 [`evals/dev_acceptance/WHOLE_AGENT_AB.md`](../evals/dev_acceptance/WHOLE_AGENT_AB.md)；消融见 [`EVIDENCE_ABLATION.md`](../evals/dev_acceptance/EVIDENCE_ABLATION.md)；开发验收见 [`evals/dev_acceptance/README.md`](../evals/dev_acceptance/README.md)。

## 2. 真实仓库配对 A/B（90 题）

### 2.1 题库

- **90 道真实仓库任务**，来自 7 个开源仓库：pytest 41、Sphinx 16、seaborn 13、pylint 9、Flask 7、xarray 3、Requests 1。
- 工作流：**45 修复**（SWE-bench 原始 issue）+ **14 功能开发**（基于 SWE-bench 历史提交的衍生任务）+ **31 测试生成**（衍生任务）。
- 筛选：沿用历史 Docker 资格校准（原版失败、参考版通过）；排除 9 个近似 API 跟进/依赖维护/运行环境类案例；按行为与仓库多样性选样，**不按历史 Agent 表现选样**。
- **不是**官方 SWE-bench 成绩；样本偏 pytest 与轻量可复现仓库；45/14/31 的划分与上游测试来源见 `WHOLE_AGENT_AB.md` §5。

### 2.2 对照定义

| 方面 | `react`（纯 ReAct） | `full`（完整架构） |
|---|---|---|
| 模型、题面、工具、隔离、公开测试、时间/步数/迭代预算、独立判分 | 相同 | 相同 |
| 任务计划、阶段限定、`complete_task` 回执 | 无 | 正式流程 |
| 验证复用、`VerifyLedger`、完成闸门、自动收尾 | 无；测试由模型自行决定 | 正式流程 |
| `goal_complete` | 模型主动申报结束，不触发验证/自动提交 | 正式验收；可自动收尾 |
| 仓库工作流来源 | 题库公开 workflow（不经过 Web 意图/Discovery） | 同一公开 workflow |

> 该实验回答「仓库执行与交付架构」的整体效果，**不能**归因到意图识别、Discovery 全部分支或变异测试。两组共享粗粒度文件授权，不能把共同策略保护算作正式架构的独有收益。

### 2.3 首轮结果（n=90 对，180 次执行）

| 工作流 | n | 纯 ReAct | 完整架构 | 差值 |
|---|---:|---:|---:|---:|
| 修复 | 45 | 24/45（53.3%） | 26/45（57.8%） | +2 |
| 功能开发 | 14 | 12/14（85.7%） | **11/14（78.6%）** | **−1** |
| 测试生成 | 31 | 23/31（74.2%） | 27/31（87.1%） | +4 |
| **总体** | **90** | **59/90（65.6%）** | **64/90（71.1%）** | **+5.6pp** |

配对（n=90）：both pass 54、both fail 21、full-only 10、ReAct-only 5；精确两侧 McNemar **p = 0.3018**。
无超时敏感性（n=84）：ReAct 57/84、full 59/84（both 52、both fail 20、ReAct-only 5、full-only 7）。

### 2.4 重复稳定性（30 题 × 3 轮）

- 预选 30 题（全部为真实仓库题：修复 15 / 功能 5 / 测试生成 10），每组同题相邻调度、AB/BA 交替、seed 20261210。
- 计划 300 槽位 = 180（R1）+ 60（R2）+ 60（R3）；**298 measured + 2 `policy_excluded`**（`pylint-dev__pylint-5743` R3 两臂；其 R1/R2 两臂均失败，R3 排除；计入 ITT 时按失败处理）。
- 3 轮均有效的 29 题：通过/失败完全一致 **ReAct 23/29（79.3%）** vs **完整架构 28/29（96.6%）**；三轮全过 **16/29（55.2%） vs 21/29（72.4%）**；三轮全败各 7 题。ReAct 6 题翻转（`pytest-10552、10624、11178、7571、9066、9780`）；完整架构仅 `pytest-10552` 翻转（F→T→F）。
- 模式计数（`whole_agent_ab01_final_review.json`）：ReAct PPP 16 / FFF 7 / FPP 1 / PFP 2 / FPF 1 / FFP 1 / PFF 1；full PPP 21 / FFF 7 / FPF 1。
- 三轮均正常结束的 27 题敏感性：一致 ReAct 22/27、full 26/27；三轮全过 15/27 vs 19/27。
- **读法**：「一致率」是重复稳定性（含全败），不是准确率；相同题目重复，不是独立样本。

### 2.5 外部基线：mini-SWE-agent

- 89 个可配对实例（90 题排除 `pylint-5743`，与已发布 89 对表一致）；mini-SWE-agent v2.4.6 官方 `DefaultAgent` + Bash 解析 + Docker 环境，适配层复用项目 Responses 客户端与请求预算；6 题预实验 + 83 次新增执行（跨批次）。
- 结果：mini **58/89（65.2%）**、纯 ReAct **59/89（66.3%）**、完整架构 **64/89（71.9%）**；full-only vs mini-only **9 vs 3**，探索性精确 p≈0.146。
- 超时：三组均无超时的 80 题上 52 / 54 / 55；mini 最终越界 7 次（全部为已有测试文件），内部两组 0 次。
- **读法**：跨批次对照（日期/并发/工具不同），不显著；`WHOLE_AGENT_AB.md` 记录 7 个越界案例与失败原因。84 题无超时敏感性与 89 对的差异见 `docs/results/mini_swe_expansion89_final_review.json`。

### 2.6 口径对照（不要混用）

| 口径 | ReAct | Full | 说明 |
|---|---:|---:|---|
| 首轮 ITT n=90（本文/README） | 59/90 = 65.6% | 64/90 = 71.1% | `pylint-5743` 按失败计入 |
| 已发布 89 对表（`WHOLE_AGENT_AB.md`） | 59/89 = 66.3% | 64/89 = 71.9% | 排除 `pylint-5743` |
| 测试生成 ITT n=31 | 23/31 = 74.2% | 27/31 = 87.1% | 同上 |
| 测试生成 89 对表 n=30 | 23/30 = 76.7% | 27/30 = 90.0% | 排除 `pylint-5743` |
| 全部 149 对（含重复轮） | 16 vs 6（full-only） | — | 91 both pass / 36 both fail；探索性 p≈0.052；重复相关，不作主要推断 |

### 2.7 限制（来自 `final_experiment_review.json` 原文）

- 首轮是主比较：90 道精选 Python 仓库题，不是无偏的完整 SWE-bench 成绩；
- 重复结果是相关的，不是额外独立题；被排除的一对在第三轮不再计分；
- 两组都使用题库提供的仓库 workflow，**没有**隔离意图路由、Discovery 或运行时变异测试；
- 两组共享基础文件授权，不能把共同策略保护归因于正式架构；
- 公开验证通过不保证隐藏行为正确；已知严格 grader 案例保留在主结果中；
- 观察到的方向不是任何单一机制因果贡献的证明。

## 3. 受控离线消融（30 个自建业务域，0 次模型 API）

数据：`evals/dev_acceptance/ablation_cases.py` 的 30 个普通 Python 业务契约（20 修复 + 10 功能）；每个状态使用**真实** `write/complete_task/run_tests/goal_complete/PlanProgress/VerifyLedger` 与**真实 pytest**（独立临时 Git 工作区），A 组为影子决策（不关闭生产闸门，仅对同一 prepared state 计算「若模型声称 done」的无强制批准），B 组为生产路径。全部预登记，失败/测量错误单列。

### 3.1 P0 完成闸门（300 状态 = 270 闸门 + 30 恢复）

- 270 闸门 = 60 正控 + 210 负控（6 类普通负控 × 30 + `stale_receipt_fresh_green` × 30）；30 恢复 = `incomplete_receipt`（内存 `PlanProgress.from_dict`）。
- A（影子）正确 60/270；B（正式）正确 **240/270**：60/60 正控批准；**180/210 负控拒绝**；**30 个 `stale_receipt_fresh_green` 被错误接受**。
- 恢复状态：**0/30** 正确拒绝（30/30 错误接受）。
- 6 类普通负控（无交付、未验证、仅定向验证、缺测试步骤、红交付、过期绿）均 30/30 拦截；等效实现 30/30 通过。
- 结果文件：`gate_ablation_p0_final_review.json`；方法见 `EVIDENCE_ABLATION.md` §4。

### 3.2 P1 双版本测试证据（210 状态 = 30 域 × 7 变体）

- 变体：reference / alternative（有效）、weak（真实但只测未改变行为）、trivial / wrong / skipped / collection（无效）。
- 共享检查 A：批准 reference 30/30、alternative 30/30、weak 30/30；trivial/wrong/skipped/collection 0/30。
- 增加双版本 B：weak **0/30**；reference/alternative 30/30；全量 210/210 正确（A 180/210）。
- 在共享检查放行的 90 状态中：A 批准 60 有效 + 30 weak；B 保留 **60/60 有效**、额外拒绝 **30/30 weak**。
- 210 状态各自在旧版/正确版/等价版三个工作区运行，共 **630 次真实 pytest**；0 模型 API。
- 结果文件：`paired_ablation_p1_final_review.json`；方法见 `EVIDENCE_ABLATION.md` §5。

### 3.3 P2 注入超时收尾（270 状态 = 30 域 × 9 故障阶段）

- 构造真实前置状态（read / complete_task / write / run_tests），只让下一次底层模型调用走 mock transport 并在 0.10s 触发 `RequestDeadlineExceeded`；真实 `ChatNode`、`RequestBudget`、`goal_complete`；收尾预留 30s。
- 预期：done 90、timeout 120、blocked 30、not_approved 30。正式 B：safe done **90/90**、blocked 30/30、timeout 150（含 120 预期 timeout + 30 not_approved 以 timeout 退出但满足 not_approved）；**180 个不允许 done 的状态 0 错误批准**；A 仅 150/270 正确。
- **270 次注入请求、180 次 pytest、0 次真实模型 API**；实现/测试/保护文件在故障后字节未变。
- 结果文件：`closeout_ablation_p2_final_review.json`；方法见 `EVIDENCE_ABLATION.md` §6。

### 3.4 P3 Scope（750 状态，独立扩展）

| 子实验 | 状态 | 正式 B 结果 | 已知漏过 |
|---|---:|---|---|
| 阶段路径登记 | 300（90 正 / 210 负） | 负控 **180/210** 拒绝；正控 90/90 | 30 个后续步骤/无关/同名旧版路径被接受 |
| 实际写入范围（写分发） | 240（90 正 / 150 负） | **150/150 越界拒绝、90/90 合法写入落地** | 0 |
| 测试对象绑定 | 210（60 正 / 150 负） | 负控 **120/150** 拒绝；正控 60/60 | 30 个同名旧版单点误选 |

- 150 次被拒写入的文件字节未变；90 次合法写入实际落盘；120 次新增真实 pytest 行为校准；0 模型 API；30 域。
- `150/150` **只适用于写分发子实验**，且前提是**已正确完成阶段授权**；不能推导「错误授权也能被拦」或「范围控制 100%」。
- 结果文件：`scope_ablation_p3_final_review.json`；方法见 `EVIDENCE_ABLATION.md` §7。

### 3.5 状态计数关系

- P0 + P1 + P2 = 300 + 210 + 270 = **780** 个预登记状态（30 域 × 26 状态）；P3 是之后独立的 **750** 状态（30 域 × 25 状态），不与 780 相加。
- 780 / 750 都不是题数，也不是真实仓库任务；状态间共享业务域，存在相关性。

## 4. 意图路由

- 题库：80 个自建场景（含复合需求、指代、只读/写边界、澄清）+ 10 个重复呈现 = **90 次**；历史真实 `gpt-6.2-sol` 通过 Web `/api/analyze`（只预览、不执行）调用，111 次 HTTP 请求。
- 总体：顶层决策（Chat/Clarify/Goal）**88/90（97.8%）**；完整契约字段检查 **78/90（86.7%）**；期望 Goal 30 次全部返回 Goal、未请求 Goal 0、错误写范围 0、可写引用 0。
- 分轮：80 场景 78 决策 / 69 完整；10 重复 10 决策 / 9 完整（`web_intent_closeout01_overall.json`）。
- 当前代码回放同一批原始回复：决策 88/90、完整 78/90；Goal 精确率 29/29、召回 **29/30**（1 次保守拒绝）。
- 另有一套 30 场景 + 10 重复的复合需求套件：决策 40/40、完整 35/40（来源：历史记录，未随公开仓库发布逐题数据）。
- **读法**：80 个不同场景，不是 90；标签自建 + AI 辅助，样本在开发中使用过；不是公开意图 benchmark。Discovery P1 的路由 44/45（97.78%）与独立 39/45（86.67%）是另一个实验，数字巧合，不可混用。

## 5. Discovery 专项

### 5.1 15 题 × 3 轮（45 次，2026-12-09）

| 指标 | 基线（rubric rev2 重算） | 最终版本 | 说明 |
|---|---:|---:|---|
| 独立行为判分 | 36/45（80.00%） | **39/45（86.67%）** | 失败保留 |
| 工作流完成 / 联合成功 | 35/45 / 35/45 | 39/45 / 39/45 | |
| 路由正确 | 35/45（77.78%） | **44/45（97.78%）** | 唯一缺路由为请求超时 |
| Discovery 端到端 | 33/45（73.33%） | **39/45（86.67%）** | 4 个步骤进入但未产生登记回执 |
| 首次提出路径正确（实际提出者） | 36/38 | **49/49** | 条件分母 |
| 首次登记被接受（实际提交者） | 1/38 | **49/49** | 条件分母，非全部 Discovery 步骤 |
| `outcome=timeout` | 0/45 | 5/45（另有 1 blocked） | 6 次未完成均有请求超时/挂起证据 |
| Agent 总墙钟 | 2,801.6s | 4,530.1s | 耗时增加，不能声称全链路提速 |

- 三轮联合成功：原 12/15、12/15、11/15 → 新 14/15、14/15、11/15；三轮全失败 3/15→0/15，但混合 2/15→5/15；行为三轮全成功 12/15→10/15，稳定失败 3/15→0/15——**不是所有统计口径都改善**。
- 6 次未完成（`discovery-compound-two-targets` ×2、`discovery-feature-new-helper`、`discovery-decoy-active-date`、`discovery-decoy-statistics-reader`、`discovery-feature-summary-zero`）均有 API 超时/请求未结束证据；失败原因与逐题表见 `docs/DISCOVERY_P1_EXPERIMENT.md`。
- 稳定失败的三道复合/定位题从 0/3 → 3/3；但 `compound-two-targets` 复测 Discovery 仍 1/3。

### 5.2 20 题一次性迁移

- 独立行为 18/20（90%）、工作流 18/20、路由 17/20（85%）、Discovery 端到端 16/20（80%）。
- 发现 3 类路由根因并离线修复；定向复跑 3 题路由 0/3→3/3；这 20 题此后成为回归集。详见 `evals/dev_acceptance/DISCOVERY_TRANSFER.md`。

**读法**：15/20 题为自建小型多文件仓库，不是真实用户仓库；3 轮重复不是 45 道独立题；改进是多项 P0/P1/主体/阶段/创建约束的合并效果，非单机制消融。

## 6. 测试生成配对（正常 / 冲突）

- 20 个业务契约 × 2 份工作区（正常实现 / 明确冲突实现）= 20 题/轮；3 轮 = **60 次**；`gpt-6.2-sol`、300s/100 steps；首次 20 题单独报告。
- 首轮 20 题：路由 15/20；预期结果 14/20（正常 8/10、冲突有效 blocked 6/10）；错误 done 0/20；越界 0/20。
- 修复后 60 次：**路由 59/60（98.3%）**；**预期结果 54/60（90%）**；正常交付 28/30（93.3%）；冲突有效 blocked 26/30（86.7%）；独立两正确版本失效见证 27/30（90%）；**错误 done 0/60、越界 0/60**；正常误阻塞 0/30。
- 三轮逐轮：R1 20/20、R2 15/20、R3 19/20；15 题三轮均符合预期、4 题两轮、1 题一轮。
- 6 次未达预期：5 次请求超时/挂起、1 次（R2 008）路由请求超时导致无 Goal；均保留在分母。
- **读法**：`9/10 blocked` 不是 90% 冲突诊断（只有 6/10 带当前有效冲突证据）；20 题重复 3 轮不是 60 个独立需求；自动冲突出口在实跑中 0 次触发（由模型主动 `blocked` 26 次）；路由修复在这些同一批题上开发，现为回归集；首轮 20 题不重算。
- 生存性/成本：60 次中 501 次请求开始、498 次结束；9 次 APITimeoutError、2 次 APIConnectionError、2 次 InternalServerError、3 次硬超时在途；输入 2,274,910 / 输出 63,562 tokens（失败/未结束请求 usage 可能缺失）。
- 详见 `evals/dev_acceptance/TESTGEN_PAIRED.md`。

## 7. 历史阶段：2026-10 旧 58 题单文件任务（已作废/被取代）

- 58 道由 SWE-bench 真实 issue 降维的单文件 pytest 任务（全部来自 `pytest-dev/pytest`）；判分用隐藏 assertions。
- 负向控制：buggy 0/58、gold 58/58、no-op 0/58、oracle 58/58；改写标识符污染对照无显著差异（p=0.7266）；控制自身被进程级 `logging` 单例污染的问题由「控制的自检」发现。
- 联网阶段：49/58 题碰过外网（215 次调用），旧 **43/58（74.1%）作废**；断网重跑 **38/58（65.5%）** vs 纯模型一次性 31/58（53.4%），McNemar p=0.118（不显著）；「收工提醒」A/B 43/58 vs 43/58（p=1.00）→ 默认关闭；关 thinking 70.7%→24.1%。
- 与 Claude Code 的同模型试点仅 n=4（2/4 vs 3/4），只作方向参考。
- 该阶段由内部工作日志记录，**未随公开仓库发布**；这里的数字只作方法学背景，**不与 §2–§6 混用**，也不作为当前项目成绩。

## 8. 复现边界

| 内容 | 当前仓库能否直接复跑 | 说明 |
|---|---|---|
| 离线回归（`pytest -q`） | ✅ 可以 | 2026-12-25 实测 2279 passed, 3 skipped（约 11 分钟；Windows / Python 3.12.3；不调 API） |
| 6 题 pilot 离线判分控制（`run --self-check`） | ✅ 可以 | 2026-12-25 实测 controls 全 True；不调 API |
| 780 状态消融（gate/paired/closeout）与 P3 scope | ❌ 当前代码不能直接复跑 | 脚本按冻结运行时指纹 `9bb749cd4cc36983db9aa02ea7fea542daa102d656fdc2d417130452437f4cd9` 校验；2026-12-25 当前树为 `634f7d9d058da1e6a73f47afb30f8c9105b4559470efaed54793a9c852b89d40`，会被拒绝；控制报告 `evals/reports/evidence_ablation_controls02/self_check.json` 未入库。复现需切回对应历史版本或重新校准（校准本身可跑：`python -m evals.dev_acceptance.ablation_calibration --self-check --output <新目录>` 180 次 pytest，0 API；但后续 gate/closeout 仍绑定冻结运行时）。 |
| 90 题真实仓库 A/B | ❌ 非一键 | 需要 Docker、本地 SWE-bench Arrow/仓库缓存（`dataset/` 未发布）、`whole_agent_repository_first02/manifest.json`（未发布）、Docker 镜像与 API 额度；入口与协议见 `WHOLE_AGENT_AB.md`、`overall_comparison`。 |
| Discovery / 测试生成 / 意图实跑 | ❌ 需 API；离线控制与回放可跑 | 控制：`discovery_benchmark --self-check`、`testgen_stability --self-check` 等；回放：`route_archive_replay`、`discovery_replay` 需要对应归档回复（`evals/data/` 含部分回归样本；完整归档未发布）。 |
| 原始逐题报告 | ❌ 未发布 | 见 `docs/results/README.md` 与 README「数据可得性」。 |

## 9. 已知局限汇总

- 90 题 A/B 不显著（p≈0.30）、功能开发 −1、样本非随机、偏 pytest；149 对合并 p≈0.052 仅探索性。
- 意图标签/合成题规格/隐藏断言/缺陷版本由作者编写（AI 辅助），存在作者偏差；真实仓库隐藏测试来自上游（第三方），但 14 功能 + 31 测试生成题为衍生任务。
- 受控消融 0 模型 API、30 域、状态相关；验证的是机制在构造状态下的决策，不是自然任务通过率或线上超时率。
- 完整闸门仍有 30/30 已知回执漏过、30/30 恢复缺回执；Scope 登记/主体绑定各漏 30 个同名旧文件；不做通用语义验证。
- 真实请求超时是 Discovery 6/45、配对 6/60 的主要直接原因；未测自然 API 超时率；未实现任务级取消。
- 测试质量/变异/覆盖仅建议证据；不证明测试覆盖全部契约；等价实现只覆盖预构造的两种。
- 单用户、单工作区、可信工作区；无通用沙箱、无多租户/调度、无并发隔离；Web 仅预览。
- 原始逐题报告未公开，外部复核受限；当前公开的聚合摘录与协议是折中。
