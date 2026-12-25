# P0/P1 系统性代码审查：正式入口、任务生命周期与执行契约

审查日期：2026-12-09。运行时代码 SHA256：`9bb749cd4cc36983db9aa02ea7fea542daa102d656fdc2d417130452437f4cd9`，与请求挂起修复后版本一致。完整源码指纹：`eb991fe90329a72ae3fda14dc959a87fb21d595b33b13a6b1ec62ef3458a4f7d`。本轮只审查、使用独立普通 Python 临时工作区复现并记录问题，不修改 Agent 运行时代码、题库或判分口径，不请求模型 API。

> 状态说明（2026-12）：本文是 2026-12-09 的审计快照，列出当时发现的问题与建议；其中 C1/C4 的实测状态、仍开放的边界与后续改动见 [README](../README.md)「已知边界与失败样本」与 [EVIDENCE_ABLATION.md](../evals/dev_acceptance/EVIDENCE_ABLATION.md)。本文的「修复建议」不代表已经实现。

## 1. 先校正实际架构

项目目前不是一个 Web 端到端执行服务。`web/server.py` 模块说明明确写了“不执行 agent”；实际路由只有 `/api/analyze`、`/api/reset`、`/api/feedback`（GET/POST）和 `/api/health`。`/api/feedback` 的 accept/decline/edit 是人工标注反馈，不是运行授权或任务启动。

三条链路分别是：

```text
Web 调试台（默认 cascade，可选择 structured）
  POST /api/analyze -> SessionStore -> analyze_structured
  -> resolve_structured_turn -> interpret -> resolve_interpretation -> _file_goal
  -> 类型化 Goal / Clarify / Chat -> _decision_payload -> 前端展示
  截止于此，不运行工具、不启动 ReAct

CLI 正式交互
  run_chat -> resolve_goal（级联路线，/goal 为显式任务命令）
  -> 按风险确认 -> _run_goal_interactive -> _build_agent 的交互 runtime / run_goal
  -> Flow -> ChatNode -> ToolCallNode -> ToolExecutor -> VerifyLedger / PlanProgress
  -> goal_complete / 自动收尾 -> 会话变更记录
  Checkpoint 由 OPENCLAW_CHECKPOINT_DIR 可选启用

隔离评测（structured）
  run_worker 启动独立进程、固定时间预算
  -> worker -> _worker -> resolve_structured_turn
  -> 保留服务端类型化 GoalSpec -> _build_agent -> goal.reset
  -> run_goal（不传 checkpoint_dir）
  -> 同一 Flow / ToolExecutor / completion gate
  -> publish_worker_result -> 控制器校验发布时间 -> 独立 grader
```

因此，前端展示结构化 Goal、CLI 能运行、structured 评测能运行，是三个已验证事实；不能合并成“Web 已能启动结构化 ReAct 任务”。现有架构可以复用，不要求为了演示重写 CLI 或统一两套意图路线。

## 2. P0：生命周期与部署边界

| 编号 | 审查结果 | 证据/影响 | 建议优先级 |
|---|---|---|---|
| L1 | Web 目前无任务执行入口、任务 ID 生命周期、取消/恢复或运行状态 API | `web/server.py:358`、`:427`、`:454`；实际路由清单见 `probes.json`。`SessionStore` 的锁保证一次会话按序分析，reset 不是执行中取消。 | P0：若要 Web 演示完整闭环，先建立最小执行入口 |
| L2 | 有限模型预算不等于全任务时间预算；工具线程没有继承该 ContextVar | `core/request_budget.py:50-119`、`tools/executor.py:201`；普通 `run_tests` 通过 `agent/create_agent.py:1739` 使用独立常量 `RUN_TESTS_TIMEOUT`，只有特定验证和 closeout 有共享 deadline。探针实际在 caller 看到 RequestBudget，在 run_tests 工具线程看不到。硬截止可能在执行工具时切断 Worker。 | P0：将不可变任务 deadline 明确传给执行器/验证/子进程；不只做线程上下文复制 |
| L3 | 缺少执行期间的用户取消和统一终止流程 | `agent/create_agent.py:2012`、`:2144`、`:2200`：同步执行，`outcome` 有 done/blocked/timeout/budget/error 等，但无 cancelled 状态；CLI 输入退出不是 ReAct 协作取消。评测硬截止的控制和报告包装位于 `evals/dev_acceptance/run.py:406`。 | P0：最小状态机与安全点停止，不把未知副作用宣布为“已取消完成” |
| L4 | 既有 Checkpoint 能恢复明确的契约进度，但不是正式任务存储/调度系统 | `agent/create_agent.py:1123`、`:2012`、`:2156`；Web 无 runtime，评测 worker 只调用 run_goal，不开启 checkpoint。目录 lease 防止同一 checkpoint 被同时写，不等于对工作区的并发任务互斥。 | P0：先单工作区单写任务；按 task_id 隔离 checkpoint，与取消/恢复联动 |
| L5 | 同进程多任务生命周期未统一 | `_build_agent` 还登记兼容全局 context，Worker 使用 `os.chdir`/环境变量，交互复用 runtime；executor 的未知副作用状态和重放表独立于 GoalState.reset。应避免直接把当前评测函数放入多个 Web 线程运行。 | P0：复用进程隔离，不进行跨任务全局状态清理式补丁 |

已存在的正向机制：285s 模型预算 + 15s closeout reserve + 300s 外层 worker 示例；有限模型等待绝对截止、迟到回复丢弃；原绿色 closeout、有效红证据 blocked；结果落盘与发布时间检查；CheckpointLease、原子快照、intent/done 日志、恢复前合同/文件摘要检查。没有必要重写它们。仍无承诺远端模型已取消；普通宿主 pytest 的执行边界和 Docker 专用 `run_project` 不同，不应宣传为通用沙箱。

建议生命周期（尚未实现）：由服务端保存经过确认的 typed GoalSpec，启动独立工作进程，状态显式区分 `queued/running/cancelling/done/blocked/timeout/cancelled/reconcile_required`；只在安全点记录已完成步骤和未知副作用，任务截止、模型截止、工具截止使用同一绝对 monotonic 时间源。保留 `done_unverified` 作为旧路径兼容，不混入 done。Web 用户点击停止只是请求取消，最终状态取决于执行线程/子进程清理及文件证据。先做单用户、本地、单工作区任务，不增加多租户与分布式调度。

现有 `max_steps_per_flow` 是一次 `Flow.run()` 的节点跃迁预算，而 `run_goal(max_iterations=...)` 是外层轮次预算；不是一个全任务累计模型调用预算。实验配置已明确记录 `max_steps_per_flow`，产品生命周期应单列累计步数/请求数及时间，不能把三者混称一个 max_steps。

## 3. P1：端到端契约检查

| 边界 | 当前机制 | 审查结论 |
|---|---|---|
| 意图 -> Goal | `interpret` 的 grounded claim、结构化输出、`_file_goal` 执行动作/文件约束校验 | 通过既有大量回归，但不是语义完整性证明；明确新建碰到已有文件有缺口（C2）。 |
| Goal -> PlanProgress | 不可变 TaskPlan、顺序依赖，任务需求带 quote/turn/symbol | 顺序与实体传递存在；“分别验收”只保留步骤边界而未转成独立强制验证契约（C3）。 |
| Discovery -> Scope | 读证据、动态主体 AST/摘要、多阶段结构关系登记，`scope_for` 取当前阶段 exact paths | 有已完成的确定性约束及回归；不宣称证明所有业务必要性。 |
| ToolExecutor -> Ledger | mutation_guard、before_execute 提前使旧绿失效、after_execute 文件摘要/真实验证 | 有守卫与版本绑定；生命周期 deadline 不贯穿所有工具（L2），工具能力不等于通用进程沙箱。 |
| Step -> Final | `complete_task` 登记产物，不默认要求每个步骤独立绿；最终 `completion_rejection` 校验当前 full evidence/测试交付/双版本 | 最终实施产物摘要存在未统一核对的问题（C1）。 |
| 恢复 -> Scope/Ledger | `contract_id`、Checkpoint 文件摘要、Discovery 回执校验；恢复清空当前绿/瞬时观测/冲突审查 | 恢复后要求新证据是正确的；普通已完成步骤的回执形状不完整也可能被接受（C4）。 |
| 普通结束/自动结束/异常 | 结构化 Done 共享 completion gate；Blocked 保留未批准事实；旧无契约任务有软闸门 | 不应把所有出口的“结束”当作通过；目前 `repro/evidence` 验收口径尚未统一（C5）。 |

### C1（最高优先级）：最终通过与此前实施产物不再一致

已复现，详见 `probes.json::receipt_after_external_revert`。使用普通临时 Python 项目，原文件只有 `value()`，用户要求新增 `double()`，模型提案和写入均正确，`complete_task` 保存了包含 double 的 SHA256 回执。随后模拟用户在编辑器中还原文件，再运行真实公开 pytest（现有测试只覆盖原 value）。此时测试全绿且对应的是当前字节，但 `goal_complete` 返回 done；`double` 已不存在、实施回执摘要与最终文件不符。现有“绿之后编辑 -> 拒绝旧绿”控制不覆盖“登记之后发生变化 -> 重新跑绿”的顺序。

根因：`agent/contracts.py:534` 的 `completion_rejection` 校验最终验证与测试/双版本证据，但没有对所有普通实施步骤的最终产物做统一摘要核对；已有 `agent/verification/closeout_guard.py::_registered_tail_rejection` 只在某些模型失败 closeout 中检查。本轮结果不是测试覆盖率不足所能解释的全部问题：即使不能证明需求语义，也能确定登记产物已不存在。

推荐复用一个统一的最新产物核对函数，显式区分同一文件后续合法步骤 supersede 的回执、当前登记版本、未登记变化；正常/自动/异常结束前均校验。发现不一致要重新登记/重新打开相关步骤，而非仅凭重跑测试转绿。此检查仍不等于语义正确性证明。

### C2：明确新建的已有文件未在规划时拒绝

已复现 `probes.json::existing_explicit_creation_destination`。在临时工作区已有 `a.py`，用户明确说“新建 a.py 文件”，模型正确输出 create，一样产生 Goal(operation=create)。`agent/planning/creation_planning.py::creation_units` 明确文件分支不查存在性；`agent/planning/interpretation_router.py:231` 只检查 modify 必须存在与测试目标文件类型。动态创建 Discovery 已检查目标不存在；显式创建路径与其语义不一致。审查探针止于 Goal，不覆盖真实文件。

建议为显式 create 同样要求新产物；若已存在应澄清或按明确授权的修改重新规划。执行前还需重新核对，而不能只在 Web 预览时检查一次。

### C3：分别验收不等于分别登记

已复现 `probes.json::explicit_separate_acceptance`。请求“修改 a.py 让 get_a 返回2；修改 b.py 让 get_b 返回3；分别验收”，实际计划是两个 bugfix 和一个末尾 verification。修改第一个文件后，真实执行 `complete_task`，没有任何测试记录却能推进到第二步。`_SEPARATE_STEPS` 用于禁止归并，`complete_task` 的 `require_passing_tests` 默认 False。日常步骤登记只是确认有效变更，不是每步独立行为验收，这本身是合理设计；但明确要求分别验收时不应只保留文字。

建议把“每步/分别验收”编译为确定性计划约束或插入验证步骤；定义需要何种证据（已注册的行为检查/当前全量验证/用户确认），避免用全局一个绿色信号代表所有具体需求。只修明确场景，不让每个普通步骤强制全量回归造成成本膨胀。

### C4：恢复状态未完整校验普通步骤回执

已复现 `probes.json::checkpoint_missing_completed_receipt`，使用独立内存中的最小两步计划；`PlanProgress.from_dict` 接受一个已完成的普通实施步骤但没有任何回执，恢复游标进入验证阶段。`agent/contracts.py:132` 对 Discovery、测试节点、已登记的创建数量有专项检查，但未要求普通已完成步骤必须有对应的真实回执。现有旧测试有直接调用 advance 构造的状态，因此修复需要区分旧兼容快照或更新测试准备方式，不可假装所有现有快照都有完整证据。

建议约束 `completed` 与对应 workflow/step ID/必要摘要/变更列表的一致性，恢复时检查如实登记的最新产物；不接受缺失事实的旧快照为新契约。快照升级应明确版本，不重新伪造证据。这属于状态不完整/迁移异常时的防御性校验，不是已观察到所有正常恢复都会失败。

### C5：验收承诺与已注册行为检查要区分

代码审查并观察到一般“先复现并确认修复后不再复现”会产生 `acceptance=repro`、无 registered runtime profile；`verification_rejection` 对普通非 tests/none 验收主要要求当前通过验证，并未通用要求原始复现与修复后复现的成对证据。专项 Docker 脚本修复及注册 repository public reproduction 才有独立复现约束。另一个边界是 `TaskRequirement` 保存具体需求引用，只有宿主预先绑定 `RequirementCheck` 的需求能成为独立硬行为闸门。普通用户未提供可执行检查时，应把“未绑定”诚实返回，不能宣传自动验证所有自然语言需求。

建议将未注册的泛化复现和正式配对复现区别标记；有明确证据要求但尚未注册时先澄清或提供可执行的受控验证方案。此项后于 C1-C4，不要求让模型充当语义裁判。

## 4. 修复顺序建议

1. **C1 + C4**：统一最终回执一致性与恢复契约（先用已有探针建立失败回归）。这两项直接影响“done”的可信度。
2. **L2 + L3**：统一有限任务的 deadline、停止状态和副作用清理。保留当前模型 watchdog，增加工具/命令明确时间预算与安全点；不把超时和用户取消混为一谈。
3. **C2 + C3**：明确新建、分别验收约束；不扩大一般写入权限。
4. **L1 + L4 + L5**：若需要演示，基于既有隔离 worker 实现最小 Web 执行闭环：服务端持有已确认 Goal，单用户/单任务运行、状态/停止/恢复、真实 completion。现在的 Preview 是有效的调试功能，不必推翻。不要让前端构造任意 GoalSpec 后直接执行。
5. **C5**：真实受控的需求检查与验收名称对齐，随后冻结架构做消融、真实仓库和展示材料；不要因泛化风险反复添加关键词。

## 5. 验证记录

- `evals/reports/p0_p1_lifecycle_audit01/probes.json`：真实路由清单、5 个已复现的差异（L2、C1–C4）、C5 规划观察。临时工作区与用户真实项目隔离，原文件未修改，不需模型 API。
- `evals/local_run/test_checkpoint.py` 是独立脚本（顶层 `sys.exit`），纳入 pytest 收集会导致 pytest collection 内部退出，不是实际 checkpoint 失败。按原方式单独运行，44 个检查通过、0 失败，`checkpoint_standalone.txt`。综合回归排除独立脚本。
- 综合回归记录：`evals/reports/p0_p1_lifecycle_audit01/regression_final.txt`，**336 passed, 1 skipped（465.00s）**，覆盖 Web、结构化合同、Checkpoint、预算、Discovery、测试交付、需求证据、双版本、创建、冲突、脚本运行、工具和工具配置。原有回归通过并不否定上述新边界探针；修复后需新增对应可执行断言。审查结束的运行时和完整源码指纹与审查开始一致。
