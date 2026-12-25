# Python 开发任务契约与恢复机制

项目在 Python 3.12 及以上版本运行。任务入口将自然语言解析为可执行契约，按步骤执行局部开发、测试编写与验证；工具执行器检查读取和写入范围，checkpoint 保存任务进度及副作用记录。

这份说明描述当前实现；历史评测数字仍按当时的运行配置解释（2026-11 的改造前基线未随公开仓库发布）。

## 启动和验证

在项目根目录执行（Python 3.12+；依赖见 `pyproject.toml` / `uv.lock`）：

```powershell
python -m venv .venv
.venv\Scripts\pip.exe install openai pyyaml fastmcp ddgs pytest pyarrow fastapi uvicorn httpx
.venv\Scripts\python.exe -m agent.create_agent
.venv\Scripts\python.exe -m pytest -q
```

若本机装有 uv，也可使用 `uv sync --all-extras --group dev`，再用 `uv run python -m ...` 运行同一入口。`agent/cli.py` 处理终端输入、任务确认和会话退出；`agent.create_agent` 保留启动入口和兼容导入。

模型配置使用 `config.yaml` 及其指定的环境变量（示例见 `.env.example`）。离线控制与单测不调用真实模型 API；真实模型评测会消耗 API 额度。

各模块的回归测试放在自己的 `tests/` 目录，例如 `intent/tests/`。验证 Structured 路由、工具执行和交付验收如何衔接的用例放在根目录 `tests/`。评测代码的单测与对应的评测包同目录存放，各套题库、历史报告和独立运行脚本可从 `evals/` 查找。

pyproject.toml 与 uv.lock 已统一为 Python >=3.12，增加 pytest 和评测所需的 pyarrow 开发依赖，并移除指向已删除 examples 包的命令入口。项目目前以仓库方式运行。

## 从输入到执行

```text
用户输入 → Structured 规则直达 / 模型结构化解析 → Reading
        → Chat / Clarify / GoalSpec + TaskPlan + 读写范围 + 验收要求
        → 风险策略与必要的确认 → 按序执行 → 验证当前代码 → 结束
```

Web 调试台和 CLI 共用 `agent.routing.structured_turn.resolve_structured_turn()`。规则命中时直接生成 Reading，其余请求由已配置的主模型生成带原文引用的结构化结果，经过校验后再作决策。Web 调试台展示决策，CLI 按风险等级确认和执行。任务风险等级和确认要求由 `agent/safety/policy.py` 计算。旧级联的离线对照仅用于检查历史评测结果。

`agent/routing/turn_commands.py` 识别取消当前请求、查询或打开上一任务的改动，以及继续修改上一任务文件。会话入口用这些规则处理待澄清状态和文件记录。

`agent/planning/interpretation_router.py` 中的 `resolve_interpretation()` 将 Reading 转为 `Chat`、`Clarify` 或 `Goal`。依赖测试结果的条件式任务会先请用户指定本轮操作。`_file_goal()` 为工作区任务生成计划、读写范围和验收要求。

这些决策类型及 `GoalSpec` 定义在 `agent/planning/decisions.py`。`agent.goal_resolver` 为旧评测提供兼容导入，指向各模块里的类型和规则。

`agent/planning/workspace.py` 提供工作区探测。CLI 用 `find_workspace()` 从启动目录定位最近的 Git 工作区，规划用 `has_test_infra()` 检查工作区根目录的测试设施。

`agent/planning/targets.py` 从指令中提取候选路径、过滤公式，并检查修改动作是否有明确对象。这些线索供规划器判断目标与需要澄清的指代。

`agent/planning/acceptance.py` 根据用户的验证要求和工作区测试设施选择任务的 `acceptance` 值。

GoalSpec 新增 plan、read_scope 和 write_scope。scope 保留为用户明确提到的路径，不再单独承担权限语义。resolver 生成的任务均携带计划；手工构建但不含 plan 的旧 GoalSpec 及旧评测仍走兼容路径。

例如“给 parser.py 新增 strict 参数，并补测试”会形成：

1. feature：修改功能。
2. test_generation：编写测试，依赖步骤 1，业务实现只读。
3. verification：执行验证，依赖步骤 2，源码写入关闭。

“给 parser.py 补边界测试，暂时不要改实现”只生成测试编写和验证两个步骤。“不要补测试”不会生成测试编写步骤；“不要运行测试”会关闭测试执行权限与对应验收步骤。

`agent/planning/task_plan.py` 生成有依赖顺序的任务步骤，并根据验收要求补齐最后的验证步骤。

明确要求“先补测试，然后实现功能”时，计划保留测试先行的顺序；中间测试可以失败，最终仍需通过验证才能结束目标。

TaskPlan 限制最多 32 个步骤，校验 action 与 operation、工作流程、向前依赖及置信度范围，支持 to_dict/from_dict。`agent/runtime/plan_progress.py` 中的 `PlanProgress` 使用连续的完成游标，拒绝跳步或恢复非法游标。当前采用确定性的顺序调度，不是并发 DAG 执行器。

执行协议现为 v4。`agent/runtime/step_completion.py` 中的 `complete_task(step_id, artifacts, evidence)` 记录步骤完成，校验实际文件范围并保存 SHA256 和验证版本；重复提交已完成的 step_id 返回已有记录，不再次推进。已在前一步生成的测试可以直接复核后复用，不要求为了推进步骤继续扩充测试。

`agent/runtime/goal_state.py` 中的 `GoalState` 保存当前目标、计划进度和文件变更记录，开始新目标时通过 `reset()` 清理上一任务的运行状态。

`agent/runtime/goal_messages.py` 生成写入对话的任务消息。`ChatNode` 在每次请求模型前读取当前步骤的具体要求，让计划推进后的下一次请求带上新的步骤要求。

`agent/runtime/goal_completion.py` 中的 `goal_complete` 只结束整个目标。存在未完成的实现或测试编写步骤时，它会指出当前 step_id，不再隐式推进。最后的 verification 步骤可以使用未被后续改动作废的已有验证，目标完成时自动记录该验证步骤；也可先显式 complete_task 再结束目标。步骤完成不证明功能语义正确，独立判分仍负责验收。契约任务交付工作区修改，不自动提交。

## 工具与范围约束

`agent/runtime/tool_dispatch.py` 接入执行前的权限检查、原文件基线采集和验证账本记账，并为契约任务启用串行分发。

`agent/runtime/tool_result_hooks.py` 在工具执行后记录 Discovery 读取证据和文件变更，并根据验证结果重开步骤或附上测试质量证据。

`agent/safety/access_scope.py` 判定路径是否属于工作区、能否读写及是否为测试文件。`agent/safety/task_scope.py` 的 `scope_for()` 根据当前任务和 Discovery 回执给出本步骤的读取与写入范围。`agent/safety/tool_guard.py` 在工具分发前检查调用是否符合当前阶段和权限范围。

| 操作 | 契约执行策略 |
|---|---|
| read / ls / grep / find | 检查解析后的实际路径属于读取范围；cwd 固定到对应工作区 |
| write / edit | 检查写入范围、目录穿越、解析后的符号链接目标及保留目录 |
| 测试编写步骤 | 允许约定测试目录或测试文件命名的路径，拒绝业务实现写入 |
| 验证步骤 | 禁止源码写入，使用 run_tests |
| bash | 限于少量检查命令，拒绝 shell 组合、重定向与不透明脚本；修改用文件工具 |
| calculate | 有界数值表达式解释器，只接受数字、基本运算和 round/abs/min/max；不执行项目代码 |
| scratch_check | 活跃契约下运行短暂 pytest 检查，独立配置、10 秒预算，结束后自动清理临时文件；不计正式验证 |
| git_commit 及未知工具 | 契约默认不授权 |

默认可读取工作区；有明确文件目标时，写入范围收敛到目标与 _scratch。请求补测试时补充 tests、test 和对应根目录测试文件的位置。没有文件路径的任务使用工作区范围。权限路径采用字面路径，不接受 glob；.git、.env、.ssh、.openclaw 等保留位置禁止任务写入。

契约模式下，同一批工具调用按原顺序执行；完成检查不会被调度到修改之前。被 scope 拒绝的调用不会留下副作用 intent，也不会把验证账本标脏。

run_tests 的目标参数支持带空格和 Windows 路径，拒绝选项注入与 shell 元字符。Python 验证使用 argv 启动进程，不经 shell 解释路径；解释器优先使用 PATH 中的 Python 可执行文件，保留本地仓库评测的虚拟环境选择。

这些是工具策略，不是操作系统安全隔离。pytest、编译检查与依赖工具会运行项目代码；恶意测试、插件、配置或并发替换路径仍需要容器、只读挂载或操作系统沙箱约束。当前仅适合可信工作区，不能把范围守卫宣传成对抗性沙箱。

v3 增加可选的 WorkspacePolicy。六题试点的执行器与判分器共享文件规则：保留公开配置、文档和已有测试；测试生成任务同时保护业务实现；只接受约定命名的新测试。规则与用户写入范围取交集，因此用户明确要求 tests/ 时不会放开根目录测试。规则序列化进公开 worker 输入，并参与 contract_id；普通开发任务未设置该规则时仍可按既有 scope 使用辅助文件。

测试预期从需求规格推导，数值疑问使用 calculate；不能运行现有实现采样，再把结果当作正确答案。scratch_check 接收最多 8192 字节的 pytest 代码，在 _scratch 下创建独立临时目录，成功、失败、收集错误和超时均清理该目录，输出末尾最多 6000 字节。拒绝已有 _scratch 符号链接或目录联接，不提供任意路径删除入口；外层进程被强制终止时不保证清理。子进程忽略父级 pytest 配置、禁用插件自动加载，不继承模型凭据环境变量。它与项目测试一样执行可信 Python，不能阻止代码自行访问文件或网络。

临时检查开始前作废旧验证证据，通过后也不记绿；最终仍需写出正式测试并调用 run_tests。calculate 不影响验证账本。显式禁用测试时也禁止 scratch_check；普通只读聊天不暴露临时执行入口。

## 验证和完成

`agent/verification/task_tests.py` 给 `run_tests` 接入当前任务的验收要求，选择执行环境并补充所需证据。`tools/verification/run_tests.py` 负责执行验证并记录结果。

手动结束和自动收尾共用 `agent/verification/completion_gate.py` 的验收判定。

VerifyLedger 记录是否有改动、历史验证通过、当前验证范围及闸门事件。新增修改或后续验证失败会使旧的当前证据失效。契约任务的最终完成依据当前证据，不再因为本任务早先通过一次就标为 done。

账本另记录 revision 和 verified_revision。run_tests 返回真实命令、退出码、原始输出尾部、可解析的 pytest 数量和结构化状态；没有可靠摘要时数量保持未知。零收集、只有跳过、超时或命令未执行均不提供验证通过证据。指定 tests 目录时展开其中的 Python 文件，避免把目录误判为没有可验证改动。

tests、repro、evidence 仍保留不同的提示要求；当前机器闸门消费 run_tests 的通过证据，并未实现通用的“复现前失败、修改后成功”双阶段证明。针对具体 bug 或新功能，独立验收测试仍是判断是否做对的必要环节。显式 none 不要求验证，并禁止 run_tests。

旧评测的软闸门仍允许提醒后结束，但存在未验证改动时会记为 done_unverified。完成分类口径已修正，旧报告不据此自动重算。

## Checkpoint

`agent/persistence/checkpoint.py` 负责快照、副作用日志和文件锁。`agent/persistence/recovery.py` 负责校验快照、恢复任务状态并接续中断的工具调用。契约的序列化、版本与 ID 由 `agent/persistence/contract_identity.py` 统一定义。

通过运行时 API 启用：

```python
runtime.goal.reset(objective, spec)
run_goal(runtime.flow, runtime.goal, runtime=runtime, checkpoint_dir=directory)
```

交互模式可设置 OPENCLAW_CHECKPOINT_DIR 指向该任务独立的恢复目录。重新启动后，应在相同工作区提交相同目标，以恢复同一契约；改变目标、范围或计划会拒绝恢复。主动开始新任务可以调用 enable_checkpoint(directory, resume=False)，旧记录会备份，不进入新任务状态。

保存内容包括任务契约摘要、计划游标、验证账本、完整消息、压缩摘要、累计计数、已执行调用及修改文件摘要。恢复时要求重新验证，不能把停机前的绿灯直接当作当前完成证据。

安全与一致性措施：

- checkpoint 临时文件写入后原子替换；副作用日志的 intent 与 done 都 flush 和 fsync。
- intent 无法持久化时，工具执行器拒绝该副作用。
- done 可携带任务状态，覆盖“工具已完成、轮次快照未落盘”的崩溃窗口；用累计调用数区分日志与快照的新旧。
- 工具调用 ID 绑定请求摘要，恢复时拒绝同 ID、不同参数的结果重放。
- 对已修改文件核对 SHA256；文件变化、契约变化或状态结构无效时拒绝使用该恢复状态。
- 副作用结果未知时不盲目重跑，保留已有确认机制；未解决的不确定状态不能完成契约任务。
- OS 文件锁阻止两个运行时同时占用同一个 checkpoint 目录，进程退出后释放锁。
- 恢复未完成的 assistant/tool 消息交换后，再请求模型；正常终止会清理快照及日志。

同一个工作区与同一个运行时仍应由单一任务拥有。目录锁不等于对工作区文件加锁，也不意味着长期记忆和全局 LLM 累加器已经具备多会话并发隔离。修改文件清单只覆盖本任务观察到的文件，不是整个依赖环境的内容快照。

## 测试依据

agent/tests/test_agent_contracts.py 覆盖只读与否定解析、复合步骤、非法计划、路径越界、受限写入、验证新鲜度、带空格路径、真实子进程崩溃、日志重放、恢复状态、外部文件变化和单写者锁。

真实子进程测试使用 os._exit(7) 模拟崩溃，全程不调用 LLM。原有独立恢复脚本仍可单独执行。符号链接测试在 Windows 无创建权限时跳过，目录穿越及普通越界测试仍执行。

后续质量评测需要分别测量功能开发通过率、测试生成缺陷检出率和意图决策带来的行为变化；本轮测试结果不能代替这些真实任务指标。


首版验证结果：Python 3.12.3 隔离环境中，默认套件 **1265 passed、1 skipped**，耗时 83.95 秒；跳过项为无符号链接创建权限的测试。四个独立离线脚本分别通过 44、22、24、22 项检查。依赖锁一致性和改动空白检查均通过。

原始日志、JUnit XML、环境版本和文件摘要见 [本轮验证结果](../evals/reports/contracts_20261118/test_summary.json)。

执行协议 v2 完整回归为 **1281 passed、1 skipped**，最后的 Git 边界与目标提示调整另经针对性回归。六题公开文件已与原运行清单逐项对比，内容不变；新增判分控制全部通过。详细结果见 [v2 验证记录](../evals/reports/completion_v2/validation.json)。

契约版本升级会改变 checkpoint 的 contract_id，因此旧契约快照不能直接用于新协议；应保留旧记录并使用新的任务恢复目录。本轮没有重跑真实模型，耗时、成本和正常收尾率的变化需由本地同题对照确认。

## 完成工具的终止边界

本地 v2 评测中，六题都成功调用 goal_complete，但其中一题在最后允许节点完成后被 max_steps 覆盖，另一题在完成后的额外模型请求中超时。原始报告保留这两个退出结果，工具层成功与进程正常退出分开解释。

修补后，ToolCallNode 在本轮工具关闭 active goal 时直接返回终止动作，先持久化工具消息与指标，再退出 Flow，不再为已结束目标额外请求模型。run_goal 在处理预算退出前确认目标是否已完成，保留明确的终止状态。普通只读对话不会因上一任务的历史 outcome 而提前停止。

离线回归覆盖有无指标采集两种场景，完成工具恰好执行在最后一个允许节点；通过限制假模型只能被调用一次，验证没有多余模型请求。评测 worker 同时改为无缓冲输出，超时时保留已打印日志。真实模型对照仍需本地复测。

## v3 离线验证

完整回归为 1306 passed、2 skipped；最后补充 UTF-8 子进程参数与文件策略路径规范校验后，针对性回归为 91 passed、2 skipped。跳过项是 Windows 环境不能创建符号链接的能力检查。六题独立判分控制全部通过，公开任务文本与初始文件均与原清单一致。本轮没有模型 API 请求。

回归覆盖折扣题的失败链路：禁止遗留探测文件、数值预期计算、临时检查在通过/失败/收集错误/超时后的清理、旧验证失效，以及写出正式测试后才能通过验证并结束目标。验证记录见 [v3 validation.json](../evals/reports/scratch_v3/validation.json)。真实模型的耗时和正常收尾率仍待本地只复测 tests-discount 确认。

## v4 批量计算、验证复用与完成摘要

calculate 保留 expression 单值调用，新增 expressions 数组，一次接收 1..16 个独立表达式，按输入顺序返回结果。两个参数必须恰好提供一个；每个表达式继续使用原来的长度、AST 节点和数值范围限制，整批中有非法表达式时返回带下标的错误，不执行任意 Python。提示优先使用批量调用，简单边界值可以直接推导。

契约任务的 run_tests 可以在同一任务、同一版本内复用成功的 Python 验证记录。复用要求规范化后的目标序列完全相同，且工作区文件内容指纹、进程环境及 Python 解释器信息一致。全量验证与定向验证不会互相替代；通过记录本身不证明一般覆盖率。文件工具修改、后续失败、临时代码检查会作废缓存；文件和配置的外部变化也会触发重新验证。force=true 强制执行，适合依赖时间、网络或工作区之外输入的测试。

复用结果明确标注本次未执行命令，metadata 中 verification_reused=true、tests_ran=false、test_commands=0；原始命令和输出作为历史通过证据保留，trace 同时记录复用标识。complete_task 提醒当前版本已验证，可直接完成验证步骤；不要求为了推进计划重跑测试。缓存只保存在进程内，最多 8 条，不从 checkpoint 恢复；last_verification 保存实际命令与计数供摘要使用。新目标与恢复后的契约仍需自己的有效验证。

文件指纹排除 Git、虚拟环境、缓存、临时检查目录及 agent 会话流水；遇到链接、不可读文件、超过 5000 个文件或 64 MiB 输入时放弃缓存并实际执行。它不监控外部依赖安装、远程服务和其他任意外部输入；此类测试应使用 force=true。旧评测及不带计划的兼容路径继续每次执行验证。

路径抽取结合表达式结构、上下文及显式目录提示过滤算式。price*(1-percent/100) 中的除法不再产生写入路径；src/utils、v1/v2、data/2026 下的文件、Windows 路径和带空格的引号路径继续保留。a/b 在缺少上下文时有歧义，此处保留普通路径，不声称能无条件识别所有表达式。

goal_complete 调用 `agent/verification/completion_summary.py` 的 `completion_report()`，从已记录产物、计划进度和验证账本生成确定性的 completion 报告；测试数量只读取执行器结果，不采用步骤 evidence 中的模型自述。工具返回摘要，checkpoint 保存报告；worker 的 final_text 使用该报告，不再取历史中最后一条 assistant 开场白。阻塞、预算退出和旧证据失效会显示实际状态，不增加结束后的模型请求。agent.json 同时保留 completion 结构和 final_text 文本。

v4 改变契约标识，旧恢复目录应保留并新建任务目录。历史结果不重写；同版本真实模型能力、成本和耗时仍需本地统一回归确认。

v4 新增 35 项回归，完整离线结果为 1341 passed、2 skipped，六题独立判分控制全部通过。另在新工作副本重放 v3 模型生成的折扣测试：37 passed，第二次相同验证复用成功，完成摘要准确显示产物、2/2 步骤与 37 passed；独立判分继续通过两个等价版本并检出 4/4 固定缺陷。该重放使用预设工具调用，没有模型推理，不计作 v4 新增能力样本。原六题公开输入逐项确认未变。见 [v4 验证记录](../evals/reports/execution_v4/validation.json) 和 [离线重放](../evals/reports/dev_acceptance/execution_v4_replay/replay.json)。

## 新任务与重复评测

独立的 transfer-v1 新增 12 个合成模块任务，修复、功能开发、测试生成各 4 题。公开规格和私有验收材料分别有冻结指纹；原六题继续作为 pilot 回归，不混合统计。评测控制器支持每题 1..10 次独立运行，并保存任务乱序种子、代码/配置指纹、依赖版本和完整调度表；agent 执行契约仍为 v4。

results.json schema_version=3 同时衡量产物、正常结束和联合成功；重复稳定性要求每题所有计划尝试均有效且至少两次运行。环境阻塞、判分异常、缺失与部分 token 分别报告，其他 worker 崩溃仍计入失败；耗时和 token 包括失败尝试，不假设 API 单价。任务计划与类型的匹配另做诊断，未纠正当前规则层对新表述的误判；这不是意图分类收益实验，也不是实际仓库泛化证明。

12 题的初始/参考/负向/过度约束判分控制已全部通过，四道测试生成参考测试检出合计 16/16 个固定缺陷，并通过 8/8 个等价正确版本。新增评测器回归覆盖重复隔离、完整分母、单轮稳定性未知、超时部分用量、环境与崩溃分类、判分错误及实现变化中止。运行方式及统计解释见 [评测说明](../evals/dev_acceptance/README.md)。尚未对新增题发送真实模型请求。

## Web 结构化测试质量评估（P1）

在 `web_structured`、`acceptance=tests` 的独立测试生成步骤中，先满足 AST 产物检测、当前版本的全量测试及精确测试节点执行验收，再尝试质量评估。若已有明确关联的前序实施步骤，仍使用 P0 的关联双版本机制，不将两种证据混为一种分数。

- `agent/verification/test_quality.py` 使用步骤收据中的新/修改测试函数，在隔离工作区重新运行未修改实现作为控制组。其他既有绿测试不进入质量评分。
- `tools/verification/pytest_quality_observer.py` 在 pytest 用例执行期间观测目标 Python 文件的行事件；分母为显式被测函数体中的 AST 语句行，不是 coverage.py 的标准语句/分支覆盖率，也不覆盖子进程、动态代码等全部执行情形。
- `tools/verification/mutation_analysis.py` 从已定位的函数体选取有限的比较边界、算术、布尔和返回常量变异，每次只改变一个词法 token；保留其余源文件内容。每个变体在新的临时副本执行同一批测试节点。
- 只有原始控制组通过、测试节点一致且出现可用的测试体失败才计为 killed；断言失败和纯异常失败分别记录。超时、收集/fixture 错误等不计入有效分母。抽样分数为 `killed / (killed + survived)`，无可判定样本时为 null；存活变体可能等价，分数不是正确性的证明。
- 默认每次质量评估最多 25 秒、每步骤最多 4 个变异、每任务最多 8 个变异；复用 P0 的工作区大小限制及任务截止时间。质量评估仅为建议证据，不降低或提高完成闸门的基础放行要求。发现真实工作区意外变化则保留原有安全阻塞机制。
- VerifyLedger 将质量记录绑定任务 generation、revision、工作区指纹及计划收据；写入或恢复后旧记录失效。同版本可以复用，`run_tests(force=True)` 可重做。主机可通过 `OPENCLAW_TEST_QUALITY=0` 关闭该附加实验用于性能对照，模型不能改变该配置。
- 临时副本并非 OS 沙箱；只用于可信、可在本地正常运行 pytest 的项目。报告为观测性证据，不替代独立隐藏判分。

离线受控验证（10 个函数 × 弱/强两种测试，共 20 组）：

```powershell
python -m evals.quality_acceptance --output evals/reports/quality02/report.json
```

输出路径必须是新的文件，以免覆盖历史报告。该实验不调用模型，使用人工构造的正反控制与预先确定的变异检出数量，检验质量评估器本身，不是 Agent 实跑通过率。

## 已登记 Python 脚本的沙箱故障诊断

第一版仅支持可信普通 Python 脚本，不支持 Web 服务健康检查、任意 Shell、安装依赖、外部服务或数据文件。Web 结构化入口识别明确的故障修复请求（如“项目运行不了，入口是 main.py，帮我修好”），将本地固定镜像和入口绑定到 `ProjectRuntimeProfile`。未指定入口时询问实际运行入口而非修改文件；未配置镜像时报告受阻，不回退到宿主机。Web `/api/analyze` 仍只是决策预览，执行宿主消费 `resolve_structured_turn` 返回的类型化 Goal 后运行 Agent。

- `tools/execution/script_sandbox.py` 复制工作区中的 Python 源码及受限测试配置到临时目录，只读挂载副本；不自动复制 `.env`、普通数据文件、Git、虚拟环境及记忆数据。预加载镜像通过本地 SHA256 ID 固定，禁网络、非 root、限制内存/CPU/进程/时间和输出，不自动拉取镜像。
- `run_project({})` 不接受模型命令、参数或镜像。仅允许在带有已登记配置的 Discovery/最终验证阶段调用。原始脚本真实非零退出（排除明显环境异常、超时等）才可完成 Discovery，之后仍按原 Scope 登记修改文件。
- 驱动证据由 `agent/runtime/script_runtime.py` 记录；原始失败基线随 PlanProgress/Checkpoint 保存，当前运行证据绑定任务、revision、镜像、配置和工作区指纹；恢复后重新验证当前版本。运行失败时可重新打开修复步骤；环境受阻不会伪造通过。没有测试基础设施时使用 `script_runtime` 验收；已有 pytest 要求时，`run_tests` 也使用同一已登记容器，且必须与最终脚本运行结果同时通过。
- 临时副本及容器限制不是面向恶意多租户的完整安全沙箱。脚本正常退出仅证明指定调用在该环境下正常结束；不证明全部业务语义正确。此入口不允许宿主 Bash 或 scratch 执行项目。

在 Docker 已启动且本地已有兼容的 Debian Python 镜像（包含 `/usr/bin/timeout`）时，先通过 `docker image ls` 查看现有镜像，不需要自动下载：

```powershell
$env:OPENCLAW_SCRIPT_IMAGE_ID = docker image inspect --format '{{.Id}}' python:3.12
python -m evals.script_runtime_acceptance --image python:3.12 --output evals/reports/script_runtime01/live.json
```

请把示例镜像名替换为机器上实际存在的镜像。可选 `--include-pytest` 需镜像已安装 pytest。上述实跑包括八组预设故障控制，不发送模型请求，输出路径须为新文件。离线专项测试 `tests/test_script_runtime.py` 使用显式的模拟容器结果，不能替代真实容器运行报告。

### 沙箱 A/B 对照评测

`evals/script_comparison.py` 提供 12 个自行构造的普通 Python 脚本任务（10 个可修复问题、2 个环境阻塞）。A 组保留静态 Discovery 与原有 pytest 闸门，B 组增加 `run_project` 的原始故障复现及修复后运行闸门。两组仍采用同一固定 Docker 镜像执行公共 pytest、同一任务规格、模型、步骤/时间预算；A 组禁止绕过控制直接在宿主执行脚本。两组模型可见文件均不包含参考实现和私有输入。

独立判分针对实际 CLI 行为，检查默认及其他输入的结果，而不要求与参考补丁文字一致。模型绕过故障正常退出但不输出正确结果、硬编码默认答案、修改保护文件均不能通过。缺少依赖/输入属于单独统计的环境阻塞任务。运行前需要通过原版、参考版、正常空退出、硬编码默认结果等负向控制，控制报告与题库、判分器及镜像版本绑定。

```powershell
python -m evals.script_comparison --image openclaw-flask-4992-eval:3.11 --output evals/reports/script_comparison_next/controls
python -m evals.script_comparison --run --workers 2 --timeout 360 --max-steps 60 --image openclaw-flask-4992-eval:3.11 --reuse-controls evals/reports/script_comparison_next/controls/controls.json --output evals/reports/script_comparison_next/live
```

`--run` 会使用项目当前配置的模型 API，默认执行 12 题 × 2 组各一次；可用 `--limit` 做小规模试跑、`--repeats` 增加独立重复。固定随机种子记录调度次序。报告分别统计独立判分、工作流完成、联合成功、错误批准完成、环境处理、耗时和模型消耗。一次运行不代表统计稳定性或真实仓库泛化能力。

## 测试产物的窄静态闸门与正式验证轨迹

`agent/verification/test_delivery.py` 负责比较测试产物的 AST 基线、登记新增或修改的测试函数，并使用当前 pytest 节点结果核对交付证据。

Web 结构化、需要 pytest 验收的测试生成步骤中，`complete_task` 对比 AST 基线后，还检查新增/修改的测试函数体。纯 `pass`、省略号、字面量返回、显而易见的恒真断言等无行为函数不能登记；现有未修改测试不受该规则影响。普通无断言调用、异常检查、明确的 fixture、装饰器、setup 或继承导致的隐式行为保守交给执行证据判断。此规则不执行用户表达式，不假装判断任意测试的语义质量；变异分数仍为建议性质量证据。最终执行验收也复查已登记的函数体，旧收据不能绕过新检查。

正式评测轨迹 `trace.json` / `trace.jsonl` 增加结构化 `step_receipt`、`step_rejection`、`completion_gate`、`test_delivery`、`requirement_evidence`、`structured_pairs`/`paired_tests` 及复用字段。普通 `verification.commands` 保存注册命令、退出码、状态、统计和 pytest 节点概况，不重复保存整套节点列表和大段日志；完整执行详情仍在验证账本及完成报告。自动收尾记录到当前轮次的 `runtime_events`，不虚增大模型请求或工具调用次数。旧轨迹不补写未观测的数据。

逐条需求的测试绑定、证据状态和最终拒绝条件位于 `agent/verification/requirement_evidence.py`。

## 动态测试主体绑定（契约版本 8）

`agent/planning/discovery_binding.py` 根据实际读取的文件和前序步骤回执绑定测试主体。

文件未知不等于测试与前置修改无关联。`intent.taxonomy.related_test_steps()` 在文件未绑定且前序实现步骤有唯一一致的符号时，仍记录 `TestSubject(file='', symbol=..., related_steps=(...), purpose=...)`。碰到多个同名步骤不自动绑定，也不将普通文本当作已定位文件。`GoalSpec` 和 `TaskPlan` 保持不可变；运行时实体由回执补足。

1. 修复/开发 Discovery 依旧登记精确的 `write_paths`。关联测试已在计划中确定时，`remember_implementation()` 在第一次实际写入之前按已登记路径存储原始内容与 SHA256。实现步骤的变更回执记录真正改变了的文件（不是所有候选路径）。
2. 后续测试 Discovery 的 `binding_hint()` 从关联步骤的已提交回执生成候选实现文件提示。独立测试任务未给出文件时，按符号检查当前步骤成功读取的普通 Python 源文件。入口中的 import、调用或现有测试中的引用不构成定义证据。用 AST 匹配函数/类/方法定义，并限制单文件大小和每次候选数量。
3. 每次成功读取动态主体候选时记录瞬时 `discovery_read_digests`。登记时重新读取有界字节并比较 digest；关联主体还需与前置实现的 `changed_artifacts` 及提交 digest 一致。没有有效观测、歧义或来源变化则拒绝登记。多个实际文件均定义同名符号时，允许用 `subject_paths` 明确选择已读候选；它只指定被测实现，不能充当 `write_paths` 或提升权限。该机制不能证明任意业务语义或同名候选中用户未明示的意图，仍需测试及独立评测。
4. 成功的 Discovery 回执额外保存 `bound_test_subjects`（规范化 file、symbol、关联步骤、purpose）和 `subject_digests`。有效主体由 `effective_test_subjects()` 从回执计算，传给 ReAct 提示、测试交付、双版本验证及独立测试质量观测。写入和提交测试前检查绑定文件是否仍为登记版本；只开放原 `write_paths` 中的新测试文件。
5. `agent/verification/structured_pairs.py` 根据关联实现步骤实际提交的变更路径构建隔离副本，恢复相关步骤的真实 pre-edit 快照，验证新生成的测试在旧版 call phase 失败而在新版通过。其他步骤的重叠修改会导致隔离条件不成立；不会悄悄复原实时工作区。没有前置实现关联时，已绑定动态文件可进入原有 AST 变异与行覆盖质量观测（仍为 advisory）。
6. `PlanProgress.from_dict` 校验动态绑定字段、读取路径、摘要与关联回执的相符性；重开步骤删除被重开的主体回执，未完成阶段的读取集合和摘要不跨 checkpoint 恢复。已采集的原始实现快照要求重新登记时保持对应目标；不能用已经修改的文件补造旧版快照。为防止旧缺失证据的进度被当成新契约，`CONTRACT_VERSION` 升为 8。版本 7 的已有运行快照不应当直接续跑新契约（历史评测报告仍可读、不得迁移为虚假证据）。

专项回归：`tests/test_dynamic_discovery_subjects.py` 重放真实 P0 的三条路径缺证据轨迹，并包含歧义同名、非法选择、读取/主体版本变化、Checkpoint 回执篡改、精确符号及原始快照测试。未修改 Discovery 独立判分器或题库。

## 多阶段 Discovery 的写入范围绑定（契约版本 9）

`agent/planning/stage_scope.py` 为存在不同计划符号、且当前现有实现的写入文件尚未绑定的多实现步骤提供额外登记守卫。它不扫描整个仓库，也不从 `evidence` 文本推断权限。单步骤、已明确文件、新建模块或无法区分计划符号的任务保持原有 Scope；本机制不宣称可解决所有业务意图歧义。

- `stage_scope_policy()` 从当前 `IntentTask.target_symbol` / `TaskRequirement.target_symbol` 和其他实现步骤中取出不同的计划符号。`observe_subject_read()` 同时记录这类阶段实际成功读取的 Python 文件摘要。登记仅分析当前读集合：最多 64 个候选、1 MiB/文件、8 MiB 总 AST 输入，候选过期必须重新读取。
- `definition_names()` / `matches_definition()` 用 AST 判断实际函数/类/方法定义，不能把 import、调用或注释当作定义。`_decide()` 根据这些定义区分当前主目标和其他步骤独有目标。当前已有定义可定位时，其他步骤独有文件即使被读取或与当前入口相关也不能提前登记；当前修复尚未观察到定义时，仍不能用已识别的其他步骤文件冒充修复目标。
- 合法多文件修改通过方向一致的静态导入链说明结构关联，例如当前实现 import `helper`，或 helper/caller import 当前实现。支持多级相对导入、常规 src 布局；存在别名冲突不猜。共同入口同时 import 两个无关模块并不构成彼此依赖。允许只读主定义、只写真正需改的 helper；链上的中间只读文件不会自动获得写权限。若一个文件确实包含两个阶段的符号，可以分别登记它（粒度为文件，不代表对函数级 diff 做了证明）。多个同名且断开的主定义不会全部自动获准。
- 如果添加新符号或语法错误导致没有观察到主定义，显式标为 `unresolved` 而非伪造 `anchored`；仍保留原有精确读/写限制，多文件集合需有结构关系。未观测的路径、动态 import、反射、真实业务必要性不能仅靠 AST 证明；遇到无法证明的跨文件关系应重新明确计划/范围，而不是用自由文本通融。
- 接受时将 `stage_scope` 写入 Discovery receipt，包含 `current_symbols`、`other_step_symbols`、`primary_paths`、`read_only_anchors`、`other_owned_paths`、`support_chains`、实际读摘要、定义命中、导入边和截断标志；`scope_for()` 与 `PlanProgress.from_dict()` 用同一纯决策函数重验回执的结构一致性。只有真正登记的 `write_paths` 生效。缺失、追加路径或前后矛盾的回执不得恢复写权限；已完成阶段的路径不会沿用到另一步。版本 9 的契约防止缺少新证据的旧阶段快照继续执行。

`tests/test_discovery_stage_scope.py` 覆盖两条真实过宽登记轨迹、正确后续步骤、合法 helper/多层 import、只读主目标、共同入口干扰、同文件不同目标、同名断开定义、尚无定义/语法错误、过期读取和损坏回执等对照。外部 Discovery 判分保持不变。
## 动态创建：按交付产物规划（契约版本 9 的可选扩展）

`agent/planning/creation_planning.py` 在结构化 Reading 转换为 TaskPlan 的阶段增加创建目标的角色消歧。目录是位置约束，模块是交付产物，函数/类是产物内部的需求；不能简单地对模型输出的每个 target 生成一对 Discovery/Feature。只有当前用户原文提供可核对的单产物证据时才归并。同一模块中的多个成员保留为各自带引用、符号的 `TaskRequirement`；不同明确文件、不同独立创建动作不会自动合并，数量或成员归属不明确、必须分别验收且无法形成安全计划的情况返回 Clarify。

- 对未知文件名的新建任务，引入可选 `IntentTask.creation_scope`，记录规范化相对目录 `directory`、每个交付步骤的文件数量 `file_count` 及各自的用户原文证据 `directory_quote` / `count_quote`。例如 `在现有 helpers 目录新建一个 Python 模块` 产生 `directory=helpers, file_count=1`，并不是提前猜定 `helpers/normalization.py`。用户明确指定的文件沿用精确路径 Scope。若模型将目录放入 references 或遗漏目录，可从当前原文中紧邻该创建动作的明确位置短语恢复；普通参照目录不会自动成为写入目的地。
- `complete_task` 在 Discovery 阶段调用 `agent/planning/creation_scope.py` 的 `validate_creation_paths()` 校验登记的真实相对 Python 文件路径，拒绝错误目录、数量错误、重复路径。原有已成功列出父目录、文件尚不存在、只读阶段不能写入等限制继续生效。只有登记通过的路径可在后续步骤写入。
- `validate_created_delivery()` 在实现提交及进度恢复时校验实际变更产物与登记路径集合相同；文件数量约束不能通过部分提交满足。`scope_for()` 与 `PlanProgress.from_dict()` 也重新校验登记约束。最终仍经过原有 VerifyLedger，不声称结构正确或文件数量正确就等于业务正确。
- 此字段为版本 9 的可选扩展。没有该字段的计划序列化身份保持不变；有该字段时参与计划身份，旧重复计划的回执不能作为新计划的有效进度。新建该类型 Goal 不需要迁移旧历史报告。

`tests/test_dynamic_creation.py` 冻结四种真实模型输出的回放（含定向实跑中将目录列为 references 的变体），覆盖合法单模块多成员、独立多模块、不同目录、重复模型行、用户分别验收、数量冲突、越界路径、登记及恢复等对照。独立行为判分和 Discovery 判分标准未改动。

## 只写测试任务的未解决失败与受控退出

`agent/verification/test_conflict.py` 增加一个独立的运行时活性守卫，不改变原本的 VerifyLedger 通过闸门。普通用户结构化 `tests` 验收、且只有一个最终 TestGeneration 交付阶段（其前可有 Analysis/Discovery）时启用；修复/开发、关联双版本、多个未完成测试交付、旧评测路径均不自动进入此机制。

1. `current_test_conflict()` 要求 VerifyLedger.last_verification 是当前 revision 实际执行的 full pytest，非复用，退出码 1；`observed_workspace` 必须属于同一 generation/当前路径/全量指纹，复核指纹、测试产物字节摘要与变更记账。仅当真正新增/改变的测试函数通过原 `submitted_nodes()` 静态检查并被实际收集执行、所有失败均来自这些函数的 call phase、setup/teardown 通过时，建立 `unresolved_test_failure` 候选。排除既有测试失败、未绑定主体、collection/fixture 错误、无测试、skip/xfail/strict XPASS、超时、写入范围违规、外部变化、证据不完整或未知副作用。有效主体仍由 Discovery receipt 或显式已绑定文件确定、检查摘要，不能因此增加生产代码写权限。该候选只是事实：“新测试与只读实现不一致”；`semantic_verdict=undetermined`，不能自动断定是业务缺陷或测试正确。
2. `ChatNode` 无工具回复和 `ToolCallNode` 完整批次结束后统一调用 `agent/runtime/automatic_closeout.py` 中的 `_review_test_conflict()`。首次当前红证据发出明确指引：检查断言和实际输出、修正真正的测试错误、不随意删改合理断言、不改实现、必要时 `goal_complete(status='blocked')`。同一 generation、step、workspace SHA256、失败节点集合摘要下，再给 2 个模型 review 响应；到期仍为同一有效红证据即运行时调用原 `goal_complete(status='blocked')`。纯文本、重复验证均纳入；红验证即使没有改文件也会递增 ledger revision，因此相同性用内容指纹与失败节点判断，不用 revision 相等。实际改变文件后旧证据立即失效，新的有效红指纹重新获得 review；无效/no-op 写入不能借重新跑同一红证据无限重置额度。守卫不在一批工具中途终止，允许批次内的真实修正及绿色验收先完成。不同失败或不同内容仍由原有任务预算限制。
3. 走原 blocked 出口，不推进失败测试的计划步骤、不把红记录写成绿色、不自动提交 Git、不修改源码或删除测试。`completion.verification.test_conflict` 保留 step、revision/generation、workspace SHA256、测试与被测文件摘要、实际失败节点与数量、已通过新增节点数、触发类型（`unchanged_test_failure` 或 `model_blocked`）。自动出口再次核对当前证据，变更后不执行自动阻塞。用户看到“断言、规格或实现哪一方错误尚未确定，需要确认或另行授权修复”。显式 blocked（原工具）即使无当前红证据仍可报告环境原因，但不附造诊断证据。
4. `test_conflict_review`、`test_conflict_closeout` 作为 runtime events 记录，不虚增模型工具调用；评测 `test_conflict_events`、`test_conflict_blockers` 单列。诊断 blocked 不是任务交付成功，原 hidden grader、Done 比例、双版本和变异质量验收均保持原口径。review 状态仅活在当前进程；checkpoint 恢复清除该 guard 并重新取得真实 pytest 证据，不从历史红记录恢复自动阻塞许可。既有契约字段无需变更，终止诊断存于 completion。

本机制不是通用语义裁判，也不能证明所有输入域需求、排除测试错误、确定外部服务状态或覆盖所有多阶段测试情形。它只为可确定的当前未解决红测试提供有界收尾，减少反复输出/重复测试。

## 模型请求挂起时的确定性收尾（有限任务预算）

`agent/verification/closeout_guard.py` 根据已登记的产物、当前验证证据和剩余预算判断能否收尾。预算允许时，运行时可执行已登记的公开检查，或登记已有有效验证证据的产物。

此前配对测试 `testgen-004` 第三轮已在实际运行中观察到 4 个新测试的 call-phase 失败，提交闸门正确拒绝；但最后一个模型请求未结束，进程一直等待到 worker 的硬截止时间。先前的 SDK `timeout` 参数不等于整个调用的绝对墙钟时限，预留的退出时间可能无法被主执行线程使用。

- `core/request_budget.py::RequestBudget.call()` 在已有有限任务 deadline 的模式中，使用独立 daemon transport 线程执行单次底层 SDK 调用，主线程按 `min(configured_timeout, task_remaining)` 的 monotonic 截止时间等待。正常返回、SDK 异常和原有重试逻辑仍沿用；若调用没有按时返回，抛出 `RequestDeadlineExceeded`（`RequestBudgetExceeded` 的子类），停止本任务继续发起请求/重试/降级。晚到的结果只进入该次局部队列，不进入 Agent 消息、工具执行或用量累加器。主线程才持有 Goal、工具、账本和事件写入职责。日志明确记录 `outcome=abandoned`、`transport_unconfirmed`、`abandoned_requests`；caller 放弃不代表远端已取消或不会计费。原 worker 硬截止时间仍是最终保护。无有限任务 deadline 的调用仍沿用既有 SDK 超时配置；这个修改不是一般 Web/CLI 多租户任务调度器。
- `ChatNode` 在已捕获的模型超时/连接等异常时先调用 `_close_test_conflict_after_model_failure()`。只有当前真实 `current_test_conflict()` 有效，且其 generation、step、workspace SHA256、失败节点集合与先前运行时 review key 一致，时间仍允许收尾，才进入自动 `goal_complete(status='blocked')`。重用原退出并再次校验 revision、文件、节点；不调用新的 pytest、不修复或删除测试、不推进红步骤、不批准 Done。未观察的红、修改后失效的证据、变更后的新红、未知副作用、局部 pytest 均不能触发。保持既有 `trigger=unchanged_test_failure`（同一未解决红记录），另加 `closeout_cause=model_request_failure` 和 `model_error_type`；正常两轮审查耗尽使用 `closeout_cause=review_limit`。前者没有收到模型 review 响应，不虚增 review 次数，也不断定测试一定正确。
- `evals/dev_acceptance/run.py` 不再把已经可靠生成的当前红证据 blocked 覆盖为 timeout；必须由真实 runtime 发布一致的终止报告。外层按 attempt ID 和 monotonic publication 时间核对，未发布、逾期、缺证据报告仍按硬超时处理。之前的绿色自动收尾和独立 grader 不变。
- `evals/experiment_metrics.py` 记录 `termination.request_failure`、`last_observed_milestone`、`final_completion_observed`（是否有报告，非完成批准），区分请求预算耗尽、主线程主动放弃等待、worker 退出时仍在途、当前红模型失败收尾；阶段观测区分无 Goal、无可确认写入、已经写入、首次验证通过/失败。缺观测用 `unobserved`，不把旧轨迹缺失当作未发生。历史报告不重新打分。请求聚合单列 `abandoned_requests`，历史 `ended` 是调用者记录的等待结束（含 abandon），新增 `transport_ends_confirmed` 区分返回/异常与未确认传输终止。

离线控制使用 `evals/data/testgen_hanging_closeout_regression.json` 冻结真实路由回复和八个工具批次，实际运行公共 pytest 并以短时等待模拟最后一次 SDK 挂起。独立 grader 和两种正确版本见证使用原题和原程序；不会把测试交付失败改判为普通任务成功。另验证无 Goal、写入前失败、过期证据、迟到响应丢弃、worker 进程能够退出及发布时间负例。
