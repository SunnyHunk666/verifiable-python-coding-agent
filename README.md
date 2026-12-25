# 可验证的 Python Coding Agent

**让「做完了」由证据批准，而不是模型自报。**
*A Python coding agent whose "done" is backed by deterministic evidence, not self-reports.*

面向 Python 仓库的修复、功能开发与测试生成：先把自然语言变成类型化契约与步骤计划，再在受控范围内执行，最后由**当前代码版本上的可回执、可复核证据**决定是否批准完成。项目同时附带一套自证可信的评测体系——独立判分器、负向控制、预登记消融，以及一份主动公开失败样本与已知边界的自我审计。

> 个人项目 / 研究原型（2026 年中起，当前主口径 2026-12）。不是生产系统，不是通用沙箱，也不是 Web 任务服务——请先读[它不是什么](#它不是什么)。

---

## 30 秒速览

- **是什么**：面向 Python 仓库任务的 Coding Agent（修复 / 功能开发 / 测试生成）。CLI 是唯一执行入口；Web 是意图调试台（只预览、不执行）；评测在独立子进程 + Docker 隔离中运行。
- **核心命题**：模型说「做完了」不算数。`goal_complete` 与自动收尾共用同一个完成闸门，核对当前代码版本上的计划回执（文件 SHA256）、全量验证、工作区指纹与测试交付证据。
- **关键机制**：规则 + 原文引用 grounded 的意图解析 → `GoalSpec` / `TaskPlan`；Discovery 读证据后的动态写入授权与阶段 Scope；双版本测试证据（同一测试在旧版失败、提交版通过，两种等价实现都通过）；模型请求挂起后的有界确定性收尾；三态 Checkpoint 恢复。
- **评测证据**（详见 [docs/EVALUATION.md](docs/EVALUATION.md)）：
  - 7 个开源仓库、90 道任务、149 对 A/B（298 次有效执行）：首轮独立判分 **59/90（65.6%）→ 64/90（71.1%）**，+5.6pp，配对精确检验 **p≈0.30（不显著）**；测试生成 **23/31（74.2%）→ 27/31（87.1%）**。
  - 30 个自建业务域、780 个受控离线状态（**0 次模型 API**）：完成闸门 60/60 合法批准、180/210 错误拒绝（另有 30 个已知回执边界未拦截）；双版本额外拒绝 30/30 弱测试并保留 60/60 有效测试；注入超时收尾 90/90 安全完成、0 错误批准。
  - 意图路由 80 场景 + 10 重复 = 90 次：顶层决策 88/90、完整契约检查 78/90（自建、AI 辅助标注）。
  - 测试生成配对 60 次：路由 59/60、预期结果 54/60、错误 done 0/60、越界 0/60。
- **自证**：先证明尺子可信（负向控制、控制的自检、外网泄漏导致旧 74.1% 作废）；失败样本与负结果保留在分母；已知边界写进[自我审计](docs/P0_P1_SYSTEM_AUDIT.md)。

---

## 它不是什么

- **不是通用执行沙箱**：普通任务在工作区以宿主进程运行 pytest；路径/命令策略是**策略守卫**，不是 OS 隔离；Docker 只用于已登记脚本与真实仓库评测。
- **不是 Web 任务服务**：Web `/api/analyze` 只预览意图与契约，不启动任务、不写文件；没有任务队列、取消状态或多租户。
- **不是生产系统**：单用户、本地、可信工作区假设；没有多会话并发隔离；checkpoint 是单写者租约，不是任务调度器。
- **不是 SWE-bench 官方成绩**：90 道任务中 45 道为 SWE-bench issue 修复，14 道功能开发与 31 道测试生成为基于 SWE-bench 历史提交的衍生任务；样本偏向 pytest 与轻量可复现仓库。
- **不是「从零手写」**：开发过程使用 AI 编码助手（Codex 等）协助实现、实验与文档；作者负责契约、判分口径、对照设计、实验与结论，详见[开发方式与声明](#开发方式与声明)。

---

## 为什么做：四个真实失败模式

| 失败模式 | 典型表现 | 本项目的处理 |
|---|---|---|
| 假完成 / 证据过期 | 模型自报 done，但改动未验证、只跑了定向测试、验证后又改了文件，或旧绿已被外部还原 | `VerifyLedger` + `PlanProgress` 回执 + revision/工作区指纹 + 完成闸门；已知回执边界如实披露 |
| 测试绿了但没用 | 新测试只覆盖未改变的旧行为（weak）、恒真、skip、收集失败，或过约束到拒绝等价实现 | 双版本证据 + 两种等价实现 + 静态/执行检查 + 抽样变异/行覆盖（仅建议证据） |
| 意图与范围失真 | 指代/复合意图被误读；未指定文件被提前写入；多阶段任务提前授权后续文件；同名旧文件误选 | 结构化 Reading → `GoalSpec`/`TaskPlan` → Discovery 动态授权 + 阶段 Scope + 创建归并 |
| 长任务不可靠 | 模型请求挂起/超时、进程崩溃重放副作用、评测链路自身被污染 | 请求绝对截止 + 有界收尾 + 副作用日志/三态恢复 + 负向控制/预登记/独立判分 |

---

## 核心设计

```text
用户输入
  → Structured 路由：规则直达 / LLM 结构化 Reading（原文引用 grounding）
  → Chat | Clarify | GoalSpec + TaskPlan + 读写范围 + 验收要求 + 风险等级
  → 风险确认（R3 需显式 yes）→ Goal 循环：ChatNode ⇄ ToolCallNode
      → Discovery：真实读取 → 登记 write_paths / 测试主体 / 阶段范围
      → 执行：write / edit / run_tests / complete_task（记录产物 SHA256 与 revision）
      → VerifyLedger：当前 revision + 工作区指纹 + 全量验证
      → 完成闸门：goal_complete / 自动收尾 / 测试冲突守卫
  → 确定性完成报告（来自回执与账本，不来自模型口述）
```

### 1. 意图 → 类型化契约，而不是自由文本

- 规则快速路径命中则直接生成 `Reading`；否则由主模型输出带**原文引用**的结构化结果，`intent/interpretation.py` 校验引用必须能在本条或上一轮用户消息中找到；模型输出非法时先修复重试一次，仍失败则 `Clarify` 而不是猜。
- `agent/planning/decisions.py` 的 `GoalSpec` 是冻结数据结构：目标、动作、读写范围、验收要求（`tests|repro|evidence|none|script_runtime`）、风险等级、`TaskPlan`、文件策略、受保护文件、提交策略、需求检查。`agent/planning/task_plan.py` 生成最多 32 步、带向前依赖的计划。
- 默认只读：没有 active goal 时写工具对模型隐藏，执行层另有 `mutation_guard` 兜底；需要确认的 Goal 先展示计划，拒绝即降级为只读；R3（敏感文件/破坏性/越界）必须输入字面 `yes`。
- 证据：意图 80 场景 + 10 重复 = 90 次实跑，顶层决策 88/90、完整契约检查 78/90；测试生成配对路由 59/60。**边界**：标签为自建 + AI 辅助，不是公开意图 benchmark；当前代码回放 Goal 召回 29/30。
- 代码：`intent/`、`agent/routing/`、`agent/planning/`、`agent/cli.py`。

### 2. Discovery：写权限来自「读过什么、证据指向哪」

- 未绑定到具体文件的修改类任务，先插入只读 Discovery 步骤；`complete_task` 的 Discovery 分支要求模型登记 `write_paths` 并提供证据，且每个路径必须**真实读过**（新建则要求 `ls` 过父目录）。
- 登记后还要通过 AST 主体绑定（`agent/planning/discovery_binding.py`，测试对象消歧）与阶段 Scope（`agent/planning/stage_scope.py`，用定义位置 + 静态导入链约束多阶段写入），最后才由 `scope_for()` 派生当前步骤的 `AccessScope`，在工具分发层强制检查（`agent/safety/tool_guard.py`）。
- 路径规则：工作区内字面相对路径、`resolve` 后仍须在根内；`.git` / `.env*` / `.ssh` / `.openclaw` 永不可写；测试生成只允许新增 `test_*.py`；创建任务核对目录与文件数量（`CreationScope`）。
- 证据：P3 Scope 专项 750 个受控状态（0 次模型 API）：在**已正确授权**的前提下，写分发子实验 150/150 个越界写入被拒、90/90 个合法写入落地；阶段路径登记 180/210、测试主体绑定 120/150——各漏过 30 个同名旧文件误选，如实保留。
- 代码：`agent/runtime/step_completion.py`、`agent/planning/`、`agent/safety/`、`agent/runtime/tool_dispatch.py`。

### 3. 完成不是自报：回执 + 当前版本验证

- `complete_task` 记录实际变更文件、SHA256、revision 与交付证据到 `PlanProgress`；`VerifyLedger` 只在真实 pytest/编译通过时置绿，并区分全量/定向；任何写操作在**执行前**使旧绿失效并递增 revision。
- `agent/verification/completion_gate.py` 是唯一批准入口：检查计划已走到验证、当前验证与工作区指纹一致、`tests` 验收必须全量绿、交付与配对证据完整；`goal_complete`（`agent/runtime/goal_completion.py`）与自动收尾（`agent/runtime/automatic_closeout.py`）共用它。完成报告由回执/账本生成，不采信模型口述。
- **已知边界（已测量、未修复）**：`stale_receipt_fresh_green`（登记后外部还原文件、再跑旧行为测试变绿）仍被接受 30/30；恢复时已完成普通步骤缺回执仍不被拒 0/30 正确拒绝。两项均预登记在消融中、未改标签，见[已知边界](#已知边界与失败样本)。
- 代码：`agent/runtime/plan_progress.py`、`agent/verification/completion_gate.py`、`tools/run_tests.py`。

### 4. 测试质量：把「绿」升级为「抓到了这次变更」

- 静态：新增/修改的测试函数不能只是 `pass`/省略号/字面量/明显恒真（`agent/verification/test_delivery.py`），且新测试必须实际执行；恒真、错误、skip、收集失败由共享检查拦截。
- 动态（结构化/仓库配对计划）：同一份新测试分别跑旧版、提交版、等价实现；要求同一节点在旧版 call-phase 失败、提交版通过，两种等价实现都通过（防止过约束）。见 `agent/verification/structured_pairs.py`、`tools/implementation_evidence.py`。
- 质量观测：行覆盖（pytest 事件 vs AST 语句行）与有界单 token 变异分析只作**建议证据**，不改变完成闸门；可被宿主环境关闭。
- 证据：P1 专项 210 个状态 / 630 次真实 pytest（0 次模型 API）：共享检查放行 60 个有效测试 + 30 个真实但无关的 weak 测试；双版本保留 60/60 有效测试、额外拒绝 30/30 weak。**边界**：只证明「对这次变更的区分能力」，不证明语义完全正确；恒真/skip 等拦截不计入双版本收益。
- 代码：`agent/verification/`、`tools/mutation_analysis.py`、`tools/pytest_quality_observer.py`。

### 5. 模型挂起 / 失败时的确定性收尾

- `core/request_budget.py`：每个任务有单调时钟 deadline；模型调用只把 SDK 调用放进 daemon transport 线程，按剩余预算等待，超时抛 `RequestDeadlineExceeded`，记录 `abandoned`/`transport_unconfirmed`，不再发起后续请求/重试/降级；迟到回复丢弃。**放弃等待 ≠ 远端已取消**。
- 挂起后不伪造完成：`agent/verification/closeout_guard.py` 在 30s 收尾预算内最多执行公开验证、登记已落盘的最后一步产物或收尾；不新开 Discovery、不写新文件、不把失效绿洗白。只写测试的红冲突则进入有界审查，保留 `blocked` 与当前失败节点/文件摘要，不自动改业务代码。
- 证据：P2 专项 270 个状态（注入 0.10s 本地 mock 超时，真实工具/pytest，0 次模型 API）：90/90 个预登记可完成状态安全 done、30/30 红冲突保留 blocked、180 个不允许 done 的状态 0 错误批准。**边界**：注入超时，不代表真实 API 超时率。
- 代码：`core/request_budget.py`、`agent/verification/closeout_guard.py`、`agent/verification/test_conflict.py`、`agent/runtime/chat_node.py`。

### 6. 断点恢复：三态、副作用日志与工作区指纹

- `agent/persistence/`：`CheckpointLease` 单写者文件锁；`SideEffectJournal` 对独占工具逐次 fsync `intent`/`done`；快照原子替换；记录契约身份、计划回执、账本、消息、计数、文件摘要。
- 恢复不是「从对话历史重放」：`done` 调用复用记录、同 id 不同参数拒绝重放、`intent`-only 的未知副作用默认**不重跑**并标记 `recovery_uncertain`（交互模式询问用户）；恢复后强制重新验证、清空瞬时冲突审查与当前绿。
- 默认不开启（`OPENCLAW_CHECKPOINT_DIR` 可选启用）；评测 worker 不使用 checkpoint。
- **边界**：恢复时普通已完成步骤缺回执的状态校验仍是已披露缺口（见 P0 消融 `incomplete_receipt` 0/30）。
- 代码：`agent/persistence/checkpoint.py`、`agent/persistence/recovery.py`、`agent/runtime/agent_runtime.py`。

### 7. LLM 容错、上下文与记忆

- 重试分类：连接/超时/5xx/429 重试，401/400 不重试；模型降级链只在非供应商级错误上生效；SDK 内部重试关闭，重试对账本可见；等待计入请求预算。没有熔断器，未处理 `retry-after`（如实列在边界）。
- 上下文：128k 默认窗口，90% 可预算时压缩，保留最近消息并生成结构化摘要；压缩边界不拆开 tool-call 组；`/compress` 可手动触发。
- 记忆：短期会话记忆 + 长期 `MEMORY.md`/主题索引 + 历史归档；容量控制含相似合并与按新近度/频率的遗忘；`memory_*` 工具可读写。**边界**：摘要/长期记忆质量尚无量化评估。
- 代码：`core/llm_client.py`、`core/llm_config.py`、`core/request_budget.py`、`core/memory.py`、`memory/manager.py`、`core/context.py`。

### 8. 评测体系：先让尺子可信

- 独立判分器与 Agent 分离：实现任务跑隐藏行为测试/上游测试；只写测试任务要求新增测试在旧版 call-phase 失败、在正确版通过，且杀死预设非等价变异；判分在独立临时副本进行。
- 评测 worker 每次尝试独立子进程、固定墙钟、超时强杀，并校验结果发布于截止之前；失败、超时、环境阻塞都保留在分母，不补跑替换。
- 预登记 + 离线校准 + 负向控制：30 个业务域的 780 个状态（闸门/双版本/收尾）与独立的 P3 750 状态均为**零模型 API** 的可重复对照；实验记录包含预期标签、失败样本与测量错误分类。
- 旧 58 题阶段（2026-10 的内部工作日志，**未随公开仓库发布**；仅作方法学背景，不与当前口径混用）留下了三条教训：负向控制本身会被进程级全局状态污染；没断网时 49/58 题碰过外网、旧 74.1% 作废（断网重跑 38/58）；一个「收工提醒」A/B 两组同为 43/58（p=1.00），因此默认关闭。
- 真实仓库外部对照：mini-SWE-agent v2.4.6 在 89 个可配对实例上 58/89，纯 ReAct 59/89，完整架构 64/89；跨批次对照，探索性 p≈0.146。**不声称「超过 mini-SWE / Claude Code」**。
- 代码：`evals/dev_acceptance/`、`evals/local_bench/`、`evals/metrics.py`、`evals/data/`。

---

## 评测结果

固定条件（未特别注明时）：主模型 `gpt-6.2-sol`（OpenAI Responses API）、真实仓库 A/B 为 600s / 100 steps / 8 iterations、测试/判分在只读 Docker 容器中执行、同一公开工作区与独立判分器；日期 2026-12-10 ~ 2026-12-14。**读数规则：不同实验分母不可相加；受控消融不是任务通过率；失败与超时留在分母；不把「方向一致」说成「统计显著」。**

| 评测 | 设置 | 结果 | 必须一起说的边界 |
|---|---|---|---|
| 真实仓库配对 A/B | 90 题 / 7 仓库（45 修复、14 功能、31 测试生成）；首轮 90 对 + 30 题重复 2 轮 = 300 槽位，298 次有效执行（149 对） | 首轮：纯 ReAct **59/90（65.6%）** vs 完整架构 **64/90（71.1%）**；修复 24/45→26/45、功能 12/14→**11/14**、测试生成 23/31（74.2%）→27/31（87.1%）；+5.6pp，full-only 10 vs ReAct-only 5，**p≈0.30（不显著）**；全部 149 对 16 vs 6（探索性 p≈0.052） | 2 次 `policy_excluded`；按 ITT n=90；已发布 89 对口径为 66.3%→71.9%；功能开发未提升；非 SWE-bench 官方成绩；原始报告未入库 |
| 重复稳定性 | 预选 30 题 × 3 轮，其中 29 题三轮均有效（1 题 R3 被排除） | 三轮通过/失败完全一致：ReAct **23/29** vs 完整架构 **28/29**；三轮全过 16/29 vs 21/29 | 「一致」包含三轮全败（各 7/29），不是准确率；同一题重复，不是独立样本 |
| 外部基线 | 89 个可配对实例；mini-SWE-agent v2.4.6 / 纯 ReAct / 完整架构 | 58/89（65.2%）/ 59/89（66.3%）/ 64/89（71.9%）；full-only 9 vs mini-only 3（探索性 p≈0.146）；mini 最终越界 7 次 | 跨批次对照（日期/并发/工具不同）；不显著；mini 越界全部是已有测试文件 |
| 完成闸门（离线） | 30 域 × 10 状态 = 300（270 实际闸门 + 30 恢复）；真实工具/`goal_complete`/pytest；0 模型 API | 60/60 合法交付批准；180/210 非法请求被拒；270 个闸门状态正确 240/270 | **30 个 `stale_receipt_fresh_green` 被错误接受**；30 个恢复缺回执状态 **0/30** 正确拒绝；均为已披露边界 |
| 双版本证据（离线） | 30 域 × 7 变体 = 210 状态；630 次真实 pytest；0 模型 API | 共享检查：60 个有效测试 + 30 个 weak 均被放行；增加双版本后保留 60/60 有效、**额外拒绝 30/30 weak** | 恒真/wrong/skip/收集失败由共享检查拦截，不计入双版本收益；30 域、无模型；不证明语义全覆盖 |
| 注入超时收尾（离线） | 30 域 × 9 故障阶段 = 270；真实 `ChatNode`/`RequestBudget`/pytest，mock transport 0.10s 超时；0 模型 API | 90/90 预登记可完成状态安全 done；30/30 红冲突保留 blocked；180 个不允许 done 的状态 **0 错误批准** | 注入超时 ≠ 真实 API 超时率；小任务本地时延不可外推；不声称自然超时率下降 |
| Scope 控制（离线） | 750 状态 = 300 登记 + 240 写分发 + 210 主体绑定；0 模型 API | 写分发（已正确授权）：**150/150 越界被拒、90/90 合法写入落地**；登记 180/210；主体绑定 120/150 | 只有写分发是 150/150；另两项各漏 30 个同名旧文件误选；不能写「范围控制 100%」 |
| 意图路由 | 80 场景 + 10 重复 = 90 次；历史实跑 GPT-6.2 Sol；Web `/api/analyze` | 顶层决策 88/90（97.8%）；完整契约检查 78/90（86.7%）；30/30 期望 Goal 在实跑中返回 | 80 个不同场景（非 90）；自建 + AI 辅助标注；当前回放 Goal 召回 29/30 |
| Discovery 专项 | 15 题 × 3 轮 = 45；300s / 100 steps；另 20 题一次性迁移 | 最终：路由 44/45、独立行为 39/45、Discovery 端到端 39/45（基线 35/45、36/45、33/45）；迁移 20 题：行为 18/20、路由 17/20、Discovery 16/20 | 自建小型多文件题；6 次未完成全部有请求超时/挂起证据；首次登记 49/49 是条件分母；不能外推普通仓库 |
| 测试生成配对 | 20 题 × 3 轮 = 60 次（正常/冲突成对）；300s / 100 steps | 路由 59/60；预期结果 54/60（90%）；错误 done 0/60；越界 0/60；正常交付 28/30、冲突有效 blocked 26/30 | 20 个工作区重复 3 轮；9/10 blocked ≠ 90% 诊断率；自动冲突出口在实跑中 0 次触发 |

完整协议、分母、逐工作流数据、失败清单与复现边界见 **[docs/EVALUATION.md](docs/EVALUATION.md)**。原始报告（`evals/reports/`）、轨迹、隐藏测试与参考补丁**未随仓库发布**（体积、完整提示词/轨迹隐私、以及避免把隐藏验收当公开题），仓库内保留的是评测代码、公开规格、预登记数据、方法说明与聚合结果。

---

## 已知边界与失败样本

| 问题 | 当前状态 | 证据 / 说明 |
|---|---|---|
| 登记回执后外部还原文件、再跑旧行为测试变绿（C1） | **未修复，已测量**：30/30 错误接受 | 完成闸门核对当前验证与指纹，但未统一重算所有普通步骤的历史回执 SHA256；`EVIDENCE_ABLATION.md` 预登记为已知边界 |
| 恢复时已完成普通步骤缺回执（C4） | **未修复，已测量**：0/30 正确拒绝 | `PlanProgress.from_dict` 未强制每个普通已完成步骤都有回执；同一消融记录 |
| 显式 `create` 已存在文件（C2） | 规划阶段未拒绝 | 存在性检查仅对 `modify`；具名 create 跳过 Discovery 的 `path.exists()` 守卫 |
| 「分别验收」只保留步骤边界（C3） | 未编译成逐步证据要求 | `require_passing_tests` 默认 false；仅禁止步骤归并 |
| 普通 `repro` 验收没有通用前后配对证明（C5） | 仅已登记 `public_repro:` 仓库配置有配对；自然语言需求不自动验证 | 未绑定的需求只做提示/标签；需求检查仅对宿主声明的 `RequirementCheck` 生效 |
| Web 无任务执行/取消/状态 API（L1） | 设计如此：仅意图调试台 | `/api/analyze` 只返回决策与契约；会话在内存 |
| 任务级 deadline 未贯穿普通工具（L2） | 部分：模型请求、收尾、验证/配对/脚本受预算约束；普通 `bash`/`run_tests` 只受单工具超时与外层 worker 强杀 | 不声称「统一 deadline」 |
| 任务执行中取消（L3） | 未实现 `cancelled` 状态 | 仅轮次级取消、CLI 确认前 Ctrl-C、评测强杀 |
| 单工作区单任务、多会话并发（L4/L5） | 未实现隔离 | checkpoint 租约按目录而非按任务；长期记忆/全局上下文指针非并发安全 |
| 真实仓库 A/B 提升不显著 | +5.6pp，p≈0.30；功能开发 −1；仅 45 个修复来自 SWE-bench issue | 不写「显著提升」「超过 mini-SWE / Claude Code」「SWE-bench 通过率」 |
| 固定模型/预算/评测样本偏差 | 模型 `gpt-6.2-sol`；7 仓库偏 pytest；90 题非随机抽样；意图标签自建 | 结论只适用于本套件；跨模型/跨仓库泛化未验证 |
| 受控消融的样本相关性 | 780 状态来自 30 个业务域（每个域 10/7/9 状态）；P3 另 750 状态 | 不是 780 道独立题、不是真实仓库；0 模型 API；无模型失败率结论 |
| 模型请求失败是真实失败主因 | Discovery 6/45、配对 6/60 的直接原因均为请求超时/挂起；注入超时只测后处理 | 未测自然 API 超时率；超时失败保留在分母 |
| 旧 58 题阶段（2026-10） | 已被 90 题真实仓库口径取代 | 联网 43/58（74.1%）因外网泄漏**作废**；断网 38/58、p=0.118；见历史工作日志（未公开） |
| 通用沙箱 / 生产可用 | 无 | 策略守卫 + 已登记脚本/仓库评测的 Docker；普通 pytest 在宿主运行；单用户可信工作区 |

> 自我审计的完整条目（含 2026-12-09 审查的 L1–L5 / C1–C5、复现探针与修复优先级）见 [docs/P0_P1_SYSTEM_AUDIT.md](docs/P0_P1_SYSTEM_AUDIT.md)；其中「修改建议」是当时建议，**不代表已实现**。

---

## 快速开始

### 环境与依赖

Python **3.12+**（本地验证环境：Windows + Python 3.12.3）。项目按「仓库方式」运行，**不要执行 `pip install -e .`**；所有命令都在仓库根目录执行。

```powershell
# 1) 创建虚拟环境并安装依赖（以 Windows PowerShell 为例；Linux/macOS 用 .venv/bin/...）
python -m venv .venv
.venv\Scripts\python.exe -m pip install -U pip
.venv\Scripts\pip.exe install openai pyyaml fastmcp ddgs pytest pyarrow fastapi uvicorn httpx
# 可选：如果本机装有 uv，可用 uv sync --all-extras --group dev（依赖见 pyproject.toml / uv.lock）
```

### 配置模型

复制 `.env.example` 为 `.env` 并填入你的密钥（`.env` 已被 `.gitignore` 忽略；不要提交、不要贴到 issue 或聊天）：

```powershell
Copy-Item .env.example .env
```

- `config.yaml` 默认 provider 为 `openai`（model `gpt-6.2-sol`），读取 `OPENAI_OFFICIAL_API_KEY`。
- 若使用其他 OpenAI 兼容供应商（如 DeepSeek），修改 `config.yaml` 的 `default` / `tiers`，填入对应 `*_API_KEY`，并把模型名/端点换成你实际可用的值；`config.yaml` 中不含任何密钥。
- `.env` 由 `core/llm.py` 的 `load_dotenv()` 载入；旧版 `OPENAI_API_KEY`/`OPENAI_BASE_URL` 仅作兼容，默认关闭。

### 运行 CLI（唯一执行入口）

```powershell
.venv\Scripts\python.exe -m agent.create_agent
```

- 普通对话默认**只读**；可以直接描述任务，或用 `/goal <目标>` 显式启动；`/goal status`、`/goal clear`、`/compress`、`quit`。
- 需要确认的 Goal 会先打印计划与风险等级；普通确认输入 `y`，R3 高风险需输入 `yes`；拒绝则本轮降级为只读。
- 工作区 = 启动目录最近的 Git 仓库根；CLI 在仓库根生成 `.openclaw/` 决策日志（已忽略）。
- 断点恢复默认关闭；需要时设置 `$env:OPENCLAW_CHECKPOINT_DIR = ".openclaw\checkpoints"` 再启动（恢复行为见[核心设计 §6](#6-断点恢复三态副作用日志与工作区指纹)）。
- 中文乱码时可先执行 `$env:PYTHONIOENCODING = "utf-8"`。

### 运行 Web 调试台（只预览，不执行）

```powershell
.venv\Scripts\python.exe -m web.server --port 8765
# 浏览器打开 http://127.0.0.1:8765
```

`/api/analyze` 只返回意图、决策、`GoalSpec`/`TaskPlan` 与风险等级，不启动工具、不写文件；`/api/feedback` 是人工标注入口。

### 离线验证（不调用模型 API）

```powershell
# 全量离线回归（2026-12-25 实测：2279 passed, 3 skipped，约 11 分钟；Windows / Python 3.12.3）
.venv\Scripts\python.exe -m pytest -q

# 6 题 pilot 的离线判分控制（初始拒绝 / 参考接受 / 错误拒绝 / 等价实现）；输出到新的 evals/reports/dev_acceptance/<时间戳>/
.venv\Scripts\python.exe -m evals.dev_acceptance.run --self-check
```

**复现边界**：已归档的 780 状态 / P3 750 状态消融是在冻结运行时指纹 `9bb749cd…` 上跑的，脚本会校验运行时 SHA 并拒绝已演进的代码；原始控制报告与运行产物也未入库。当前工作树的运行时指纹已不同，直接重跑这些脚本会被拒绝。要复现需切到对应历史版本或重新校准（[docs/EVALUATION.md](docs/EVALUATION.md)「复现边界」）。

### 真实模型评测（消耗 API 额度）

```powershell
# 6 题 pilot（每任务 300s 预算；先跑离线控制再跑）
.venv\Scripts\python.exe -m evals.dev_acceptance.run --self-check
.venv\Scripts\python.exe -m evals.dev_acceptance.run --run --timeout 300

# 12 题 transfer × 3 轮（会消耗更多额度；见 evals/dev_acceptance/README.md）
.venv\Scripts\python.exe -m evals.dev_acceptance.run --run --suite transfer --repeats 3 --timeout 300

# 90 题真实仓库配对 A/B 需要：Docker、本地 SWE-bench Arrow/仓库缓存、whole_agent_repository_first02 manifest，
# 以及 overall_comparison 的 --preflight / --run；这些数据与预注册清单未随仓库发布，见 WHOLE_AGENT_AB.md。
```

所有实跑都会新建报告目录并保留失败/超时记录，不会覆盖已有 `results.json`。报告默认写入 `evals/reports/`（已忽略，不入库）。

### 数据说明

- `dataset/` 下的 SWE-bench 导出/缓存（`export/`、`swebench/`、`swebenchall/`）不随仓库发布；`evals/generated/` 是 2026-10 旧 58 题阶段的**单文件开发集**（含参考解/断言，属于公开开发集、不是留出基准），保留用于历史复现与负向控制，**不要**当 SWE-bench 成绩。
- 回归测试依赖的 `evals/data/` 与 `evals/dev_acceptance/` 公开题目、判分器均随仓库发布。

---

## 仓库结构

```text
agent/
  routing/       结构化轮次路由（Chat/Clarify/Goal、追问、取消）
  planning/      GoalSpec、TaskPlan、意图→计划、Discovery 主体/阶段 Scope、创建约束
  runtime/       Goal 循环、ChatNode/ToolCallNode、完成/自动收尾、运行上下文、脚本运行时
  verification/  完成闸门、测试交付/冲突、双版本证据、需求检查、收尾守卫
  safety/        风险策略、确认、AccessScope、工具守卫
  persistence/   Checkpoint、副作用日志、恢复状态校验
intent/          规则/信号/原文 grounding/结构化 Reading/意图词表
tools/           工具与执行器（read/write/edit/bash/grep/…、run_tests、VerifyLedger、safety、mutation、Docker）
core/            LLM 多供应商客户端与容错、请求预算、上下文/记忆、Flow 节点
memory/          长期记忆管理（MEMORY.md/主题/历史/容量控制）
telemetry/       决策日志（JSONL）
web/             FastAPI 意图调试台（预览，不执行）
evals/
  dev_acceptance/ 开发验收、Discovery/测试生成专项、预注册消融、90 题配对、mini-SWE 对照
  local_bench/    真实仓库 Docker 评测与仓库题筛选/校准
  data/           回归测试与归档回复数据
  generated/      旧 58 题单文件开发集（历史）
tests/ + */tests/ 离线回归（pytest.ini 统一收集 11 个测试目录）
docs/            设计契约、评测、自我审计、实验记录
```

**想直接看代码**：先看 [`agent/verification/completion_gate.py`](agent/verification/completion_gate.py)（完成闸门）、[`agent/runtime/step_completion.py`](agent/runtime/step_completion.py)（回执与 Discovery）、[`core/request_budget.py`](core/request_budget.py)（请求截止与收尾预算）、[`agent/persistence/recovery.py`](agent/persistence/recovery.py)（恢复校验）、[`agent/planning/interpretation_router.py`](agent/planning/interpretation_router.py)（意图→计划）。

---

## 文档导航

| 文档 | 内容 |
|---|---|
| [docs/EVALUATION.md](docs/EVALUATION.md) | 评测协议、全部结果与分母、失败清单、复现边界（**先读这个再引用数字**） |
| [docs/results/README.md](docs/results/README.md) | 聚合结果摘录与 SHA256 清单：90 题复核、P0–P3 消融、mini-SWE、意图路由（不含轨迹/隐藏测试） |
| [docs/AGENT_CONTRACTS.md](docs/AGENT_CONTRACTS.md) | 当前任务契约与恢复机制：输入→契约→范围→验证→完成→恢复（含 v2–v9 演进） |
| [docs/P0_P1_SYSTEM_AUDIT.md](docs/P0_P1_SYSTEM_AUDIT.md) | 2026-12-09 系统性自我审计：L1–L5、C1–C5 缺陷与复现探针（修改建议≠已实现） |
| [evals/dev_acceptance/README.md](evals/dev_acceptance/README.md) | 开发验收/重复评测的协议与命令（pilot / transfer / 判分器 / 成本口径） |
| [evals/dev_acceptance/WHOLE_AGENT_AB.md](evals/dev_acceptance/WHOLE_AGENT_AB.md) | 90 题真实仓库配对实验的题库、对照定义、文件审计、mini-SWE 对照 |
| [evals/dev_acceptance/EVIDENCE_ABLATION.md](evals/dev_acceptance/EVIDENCE_ABLATION.md) | 780 状态受控消融（闸门/双版本/收尾）与 P3 Scope 750 状态 |
| [evals/dev_acceptance/TESTGEN_PAIRED.md](evals/dev_acceptance/TESTGEN_PAIRED.md) | 测试生成配对（正常/冲突）60 次实跑与路由修复回归 |
| [evals/dev_acceptance/DISCOVERY_BENCHMARK.md](evals/dev_acceptance/DISCOVERY_BENCHMARK.md) · [DISCOVERY_TRANSFER.md](evals/dev_acceptance/DISCOVERY_TRANSFER.md) | Discovery 15 题专项与 20 题迁移评测 |
| [docs/DISCOVERY_P1_EXPERIMENT.md](docs/DISCOVERY_P1_EXPERIMENT.md) | Discovery 专项基线→最终版本的完整成绩、失败归因与耗时/成本变化 |
| [evals/generated/](evals/generated/) | 旧 58 题单文件开发集（含参考解/断言，历史用途） |

> 原始评测报告、worker 日志、轨迹、隐藏测试与参考补丁未随仓库发布。文档中指向 `evals/reports/...` 的链接是实验当时的本地产物路径，公开仓库中不可访问；聚合结果与方法以本 README 与 `docs/EVALUATION.md` 为准。

---

## 开发方式与声明

- **开发方式**：本项目的实现、实验执行与文档在开发过程中使用了 AI 编码助手（Codex 等）协作完成；任务定义、契约与判分口径、对照/消融设计、实验执行与结论由作者主导并负责。仓库中的实验文档保留了设置、分母、失败样本与已知边界，便于独立复核；公开仓库的提交历史是整理后的快照。
- **项目代号**：`OpenClaw` 是早期内部代号，环境变量前缀（`OPENCLAW_*`）、`.openclaw/` 数据目录、Docker 镜像标签等沿用至今；当前项目定位以本 README 为准。
- **数据与归属**：真实仓库评测使用 SWE-bench（MIT）来源的 issue 与补丁、pytest / Sphinx / seaborn / pylint / Flask / xarray / Requests 等开源仓库；任务筛选、衍生任务与判分器为项目自建。`evals/generated/` 为基于 SWE-bench 历史提交降维的旧 58 题开发集，含参考解与断言，**不构成官方 SWE-bench 基准成绩**。
- **数据可得性**：原始报告与轨迹未公开（体积、完整提示词/隐藏测试/轨迹隐私）；如需复核某个数字，请以 `docs/EVALUATION.md` 的协议与聚合结果为准，或在本地用真实 API/Docker 重跑（成本较高）。
- **许可证**：[MIT](LICENSE)。欢迎 issue / PR 指出错误或复现问题；本项目是个人研究原型，维护精力有限，不承诺生产支持。

---

## 路线图（均未完成）

- 修复 C1/C4 回执边界（登记后回执统一重算、恢复强制完整回执），并补对应失败回归；
- 统一任务级 deadline 并传递到普通工具/子进程；任务级 `cancelled` 状态与安全点停止；
- Web 最小执行闭环（服务端持有已确认 `GoalSpec`、单用户单任务、状态/停止/恢复）；
- 并发隔离与按任务 checkpoint；长期记忆/摘要质量评估；prompt 自动优化；
- 公开脱敏的 `docs/results/` 聚合 JSON 与 CI（仅离线测试，不调 API）；补充 UI / CLI 截图。

> 以上为计划，不代表已实现；当前能力以本文、[docs/EVALUATION.md](docs/EVALUATION.md) 与 [docs/P0_P1_SYSTEM_AUDIT.md](docs/P0_P1_SYSTEM_AUDIT.md) 为准。

---

## English overview

A personal research prototype: a **verifiable coding agent for Python repositories** (bug fixes, feature work and test generation). "Done" is not self-reported — the runtime approves delivery from step receipts (file SHA-256), revision- and workspace-bound verification, and dual-version test evidence (new tests must fail on the old version and pass on the submitted and equivalent implementations); scope is gated by read evidence, AST subject binding and stage imports; hung model calls get a bounded, evidence-preserving closeout; checkpoint/recovery is journaled with unknown-side-effect handling.

Evaluation is paired and failure-preserving: 90 real-repository tasks from 7 open-source projects, 149 A/B pairs (298 measured runs), first-round independent pass **59/90 (65.6%) → 64/90 (71.1%)** (+5.6 pp, paired exact p≈0.30, not significant); test generation 23/31 → 27/31. Separately, 780 controlled offline states over 30 authored domains (zero model API calls) test the completion gate, dual-version test acceptance and injected-timeout closeout. Known gaps — including 30 stale-receipt false accepts, 30 restore-receipt misses, Web being preview-only, and no general sandbox — are documented rather than hidden.

The 780-state ablations ran against a frozen runtime fingerprint; the current tree has moved on, and the archived raw reports are not included. Start with [docs/EVALUATION.md](docs/EVALUATION.md) before citing any number.
