# Python 开发验收与重复评测

> 原始逐题报告与轨迹未随公开仓库发布；聚合结果见 `docs/results/` 与 `docs/EVALUATION.md`，文中的 `evals/reports/...` 为实验当时本地产物路径。

当前提供两个独立套件：pilot 为原来的 6 题开发回归，transfer-v1 为新增的 12 题迁移评测，每类任务 4 题。新增题目此前没有用当前 agent 做真实模型运行，但仍是新编写的模块级合成任务，不能称作真实仓库泛化或严格盲测。两套件分别统计，不合并抬高样本数。

## 新增 12 题与重复运行

| 类型 | 覆盖行为 |
|---|---|
| 修复 | 嵌套区间合并与输入保护、配置中的假值、带符号闭区间展开、时间窗口过期边界 |
| 功能 | 稳定分组与迭代器、时长解析、无实际睡眠的退避序列、稳定拓扑批次与环检测 |
| 测试生成 | 标识符归一化、字段选择与缺失值、有界 FIFO 队列、CSV 字段转义 |

transfer_cases.py 保存公开规格和私有验收材料；四道测试生成题各有 4 个固定缺陷和 2 个等价实现。transfer_manifest.json 固定公开材料与完整验收材料的 SHA256。加载时核对指纹；发现内容变化会拒绝沿用 transfer-v1，应另建版本并保留旧数据。第一次看到真实模型结果后，针对同题调整 agent 得到的分数应标记为回归，不能继续称作首次未见任务结果。

在特殊 IP 下，从项目根目录执行正式重复评测：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\evals\dev_acceptance\run_local.ps1 -Suite transfer -Repeats 3
```

这会运行 **12 题 × 3 次，共 36 次模型任务**。每次仍最多 300 秒，模型墙钟预算上限合计 3 小时，另加离线控制和判分时间；会产生相应 API 消耗。脚本执行前显示尝试次数与预算，不改变模型或网络配置。若只想做一轮探索，可以使用 -Repeats 1；单轮不会报告重复稳定性。

先做本地检查或离线判分控制，这两条都不访问模型 API：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\evals\dev_acceptance\run_local.ps1 -Suite transfer -Repeats 3 -CheckOnly
powershell -NoProfile -ExecutionPolicy Bypass -File .\evals\dev_acceptance\run_local.ps1 -Suite transfer -SelfCheckOnly
```

-Tasks 可选择该套件内的任务；-Seed 固定重复轮次中的任务乱序，默认 0。每次重复都有新工作副本、新 Git 基线、新 worker 进程和记忆目录，保存在 repeat_001/任务名 等目录，不复用前一次产物。

results.json schema_version=3 保留原有产物通过和正常结束计数，新增 joint_passed（两者同时满足）、每题的重复成功频率与 all_repeats_passed。只有至少重复两次且该题所有计划尝试均有有效结果，才判定“每次都成功”；缺失、环境阻塞或判分异常时稳定性标为未知，不把少跑的轮次算成功。至少一次成功只作为描述字段，不包装成一次成功即可证明稳定。

已知的执行前连接/鉴权阻塞与判分器异常单列；其他 worker 崩溃仍计入能力失败，避免通过排除崩溃抬高成功率。超时会保留 progress.json 中最后观察到的 token 和调用数，标记为部分记录。成本统计包括失败尝试，显示输入/输出 token、耗时的合计、均值、中位数和最近秩 P95；缺失及部分用量单列，不按零成本处理，也不假设提供商价格折算金额。报告同时指明整个计划的用量是否已完整计入。

run_manifest.json 保存套件与验收指纹、代码/配置指纹、依赖版本、调度顺序及预算。运行中代码或配置文件变化会终止测量，保留 complete=false 的部分结果，防止混用实现版本。每次尝试记录实际模型、契约、工具和计划；同题重复存在相关性，本报告不把它们当成独立样本生成统计置信声明。

当前 intent 仍采用规则替身。离线路由预检已发现“不修改实现”可能生成额外修改步骤，类型描述 int/float 等也可能进入显式路径。评测保留这些当前缺陷，不改写提示或自动纠正计划；plan_diagnostic 另外记录按任务类型预期的流程、实际流程、匹配情况与额外路径。这是计划结构诊断，不是完整意图分类准确率；成功判分仍独立检查实际产物与受保护文件。

原 pilot 的使用方式、历史公开任务和模型行为不因这次扩充而改变；变化的是评测控制器与报告口径。原始报告保留原 schema 与当时结果，不重算覆盖。

## 原六任务试点

`run_local.ps1 -ContextAB` 对窗口过期、字段选择和退避各执行一次对照组和一次预载组，共 6 次。各题的两次运行相邻，交替安排先跑哪一组。两组各自使用新工作区和 300 秒预算，沿用 v7 契约和相同判分器。预载组在第一条任务消息中附上公开目录和四份公开文件，快照上限为 16 KiB。对照组按常规方式自行读取。Python 入口也支持 `--public-context control|preload|ab`。

A/B 的 `results.json` 按 `arms` 汇报判分、完成、用量和模型请求耗时，`pairs` 保存同题配对结果。首次写入按第一条成功返回的 `write` 或 `edit` 记录，计时从启动 worker 开始，模型请求数包含此前重试。未观察到写入时保持空值。只有两组都观察到写入且结果可比较时，才计算耗时差。三对结果用于检查机制和方向，重复稳定性需要更多样本。

契约 v7 支持同一模型轮次提交最终验证和产物记录。先调用 `run_tests({})`，再按计划顺序调用带 `require_passing_tests=true` 的 `complete_task`。整批按顺序执行，验证失败时这些记录不会推进，当前修改步骤仍可继续。验证通过且产物均已记录后，运行时直接收尾。

`run_local.ps1 -BatchDiagnostic` 在每题 300 秒预算下复测窗口过期、字段选择和退避，每题两次。与上一轮相同题目的记录比较时，观察联合成功、首次写入前的请求数、全套验证通过后的请求数，以及请求耗时分布。历史对照可定位流程差异，单次模型采样和服务耗时变化会影响比较。

契约 v6 在整批工具执行完后检查收尾条件。以测试为验收的任务，正式产物步骤均已记录且当前版本的全套验证通过时，由运行时完成末尾的验证步骤并生成摘要。结果中的 `completion.trigger=verified_plan` 表示自动收尾。检查失败、变更使验证失效或恢复状态不确定时，任务保持进行中。恢复时仍需重新验证。

排查超时和计划时，可运行 `run_local.ps1 -Diagnostic`。它选取窗口过期、CSV 转义和时长解析三题，每题两次，每次 300 秒。每个尝试单独保存 `requests.jsonl`，记录模型请求的开始、结束、剩余预算、重试等待和已返回的 token 数。汇总报告的 `agent.requests.in_flight` 列出终止时尚未观察到结束的请求。客户端以剩余预算限制每个请求和重试，父进程保留整任务墙钟上限。请求耗时包含服务端和网络等待，日志无法单独归因到其中某一环节。

判分器 v2 使用 pytest 的逐用例收集和执行记录。原有测试及隐藏验收按文件确认执行通过。每个正确版本还必须有至少一个新增用例实际通过，包括 setup、call 和 teardown。参数化隐藏测试的通过数、跳过和预期失败均不能替代新增用例。缺陷检出要求同一个新增用例在原版通过、在缺陷版的测试体失败，并排除收集及测试准备、清理阶段错误。历史报告按当时的判分器版本解释。逐用例记录用于可信工作区的常规评测，同作者编写的规格与验收仍需独立评审。

本试点包含 6 个新编写的合成 Python 小项目，每类 2 个任务。它用于检验任务契约、实现、测试和独立判分的完整链路，不能用于宣称真实仓库上的泛化性能。

| 类型 | 任务 ID | 验收 |
|---|---|---|
| 修复 | fix-empty-mean、fix-inclusive-clamp | 隐藏行为测试、原有回归测试、新增测试、范围审计 |
| 功能开发 | feature-strict-record、feature-chunked | 隐藏需求验收、兼容性、输入保护与异常处理、新增测试 |
| 测试生成 | tests-tag-parser、tests-discount | 正确实现通过，分别发现 4 个固定缺陷版本，业务实现保持原样 |

cases.py 保存规范、初始代码、参考实现、隐藏断言和缺陷版本。setup 仅将公开规范、初始实现和原有测试写入 agent 工作区。worker 进程读取公开任务文件，普通开发任务使用 Structured 路由及其 TaskPlan 和 scope，仓库对照题使用预先登记的工作流。历史级联报告沿用原始运行口径。

grader 在 agent 停止后，另外创建临时目录判分。原有测试、README 和 pytest 配置不可修改；实现任务可修改目标模块并新增 tests/test_*.py，测试生成任务只允许新增测试。缺少实现、缺少新增测试、跳过或未执行有效新测试都不能通过。导入、收集、环境错误和超时不能算缺陷检出。

每个任务保留独立工作副本、agent.log、trace.json、progress.json、agent.json 及独立判分输出。连接或鉴权问题单列为环境阻塞；正常的任务超时作为预算下失败记录。结果按三类任务分别汇总，不合并成一个总通过率。

v2 在每题工作副本内创建真正的 Git 仓库，只提交公开初始文件作为 baseline，并清除影响 Git 定位的环境变量。Git 命令必须确认仓库根和元数据属于该题工作区。旧运行的空 .git 标记不再使用。

判分新增两种等价正确实现（包括空异常消息和不同内部写法），并验证过度约束测试会被拒绝。缺陷检出与正确版本误报分别记录，不因检出 4/4 缺陷就忽略误报。

results.json schema_version=2 将 artifact_passed、workflow_done、budget_exhausted 分开；旧 passed 字段保留为产物判分兼容字段。max_steps、max_iterations 和 timeout 单独记录。启动脚本显示产物通过、正常收尾及预算退出三列。模型、六题公开任务、默认 300 秒墙钟、8 轮和每轮 30 节点预算保持原对照设置；原始运行报告不重写。

执行契约 v3 为每题传入公开文件策略，与判分器复用同一套文件规则；额外文件在文件工具写入前检查，用户限定的更窄写入范围继续生效。新增 calculate 用于按规格计算数值，scratch_check 用于自动清理的临时检查，避免把探测文件留在 tests/。临时检查不会成为正式验收证据；正式测试预期必须来自规格。agent.json 的 settings 记录契约版本、文件策略和实际工具集合；本轮执行协议与 v2 不同，比较时需标注该变化。

当前执行契约为 v4：calculate 新增 expressions 批量接口（最多 16 项）；同一任务内完全相同、输入未变的成功 Python 验证可复用，force=true 强制重跑。复用调用的 trace 标明 verification_reused=true、tests_ran=false，不能当作又执行了一轮测试。范围抽取过滤公式中的除法伪路径。agent.json 的 completion 与 final_text 来自实际步骤和验证记录，不再沿用 assistant 的历史开场白；结束后不额外请求模型。

v3 的 local_20261118_190131_79edf7 折扣题已正常完成，新增 36 条测试，正确版本及 2 个等价版本均为 37 passed，检出 4/4 固定缺陷，未修改受保护文件。该记录仅是一题单次通过，不能与旧版本其他题拼接成 v4 六题全部通过。v4 保持原模型、公开题目与默认预算，完成离线验证后需要本地同版本统一回归。

运行命令：

Windows 本地运行：切换到可访问模型 API 的 IP 后，在项目根目录执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\evals\dev_acceptance\run_local.ps1
```

默认使用项目 .venv 的 Python，每题最多 300 秒。脚本不修改代理、IP 或系统设置，也不自动安装依赖。结果保存到新建的 evals/reports/dev_acceptance/local_时间_随机标识 目录，运行结束后把该目录路径提供给分析者/分析脚本即可分析。日志不打印 API key。

仅检查本地配置（不访问 API），或者只运行离线判分控制：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\evals\dev_acceptance\run_local.ps1 -CheckOnly
powershell -NoProfile -ExecutionPolicy Bypass -File .\evals\dev_acceptance\run_local.ps1 -SelfCheckOnly
```

先试一道任务，或延长每题预算：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\evals\dev_acceptance\run_local.ps1 -Tasks fix-empty-mean -TimeoutSeconds 600
```

PythonPath 可指定其他 Python 可执行文件，OutputPath 可指定一个尚不存在的结果目录。脚本保存 preflight.log、launcher.log；逐题目录保存 agent.log、progress.json、trace.json 和 agent.json，根目录的 results.json 保存独立判分与分类汇总。配置检查不证明特殊 IP 已连通；若 API 连接仍失败，应检查逐题 agent.log。

已有 Python 命令仍可直接使用：

```powershell
uv run python -m evals.dev_acceptance.run --self-check
uv run python -m evals.dev_acceptance.run --run --timeout 300
uv run python -m evals.dev_acceptance.run --run --task feature-chunked --output evals/reports/dev_acceptance/one_run
```

每次真实运行均先运行判分控制；已有 results.json 的目录不会被覆盖。默认单任务墙钟上限为 300 秒，goal loop 最多 8 轮，每轮最多 30 次 Flow 节点跃迁。使用 config.yaml 的 primary 模型，并从项目 .env 加载凭据；不会把 .env 复制到任务工作区。

已有离线结果：6 个任务的初始状态全部被拒绝；参考实现或参考测试全部被接受；错误实现或无效测试全部被拒绝。两道测试生成题的参考测试分别检出 4/4 个缺陷。

- [v2 判分控制与过度约束检查](../reports/dev_acceptance/controls_completion_v2_final/controls/self_check.json)
- [拟发送的公开任务材料](../reports/dev_acceptance/payload_manifest.json)
- [当前联网阻塞记录](../reports/dev_acceptance/environment_blocker.json)

首轮真实模型尝试在工具执行前发生 API 连接错误，随后联网提权被自动审批拒绝。agent_v1 为不完整、不可用于能力统计的记录。用户后来本地运行了六题：local_20261118_172345_9693ba 的产物为 6/6，但原始退出记录受完成后额外调用及预算状态覆盖影响，不能直接当作 6/6 正常收尾。终止边界修补后，local_20261118_181804_d4b186 的 feature-chunked 正常完成且产物通过；local_20261118_182218_9aba6c 的 tests-discount 因临时探测与清理循环超时，产物也因遗留 tests/_probe.py 未通过。本轮 v3 针对此失败链路修补，尚需本地同题复测。

保持原模型与 300 秒预算，只复测折扣题：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\evals\dev_acceptance\run_local.ps1 -Tasks tests-discount
```

成功需同时满足：artifact_passed=true、workflow_done=true、budget_exhausted=false；测试需在正确实现和等价实现上通过，并检出固定的 4 个缺陷。旧运行和公开任务文件均保留。

run_local.ps1 已通过本地配置检查和完整离线判分控制。判分器明确使用临时目录内的 pytest 配置，并通过 --confcutdir 阻止父目录 conftest 影响收集；对应的 7 项判分器测试已通过。此次脚本验证没有发送模型请求。

目前的隔离是工具读写范围与独立工作副本，不是 OS 沙箱。测试会执行生成代码，判分器也不是对抗性安全评测系统。固定缺陷集只能衡量本试点中的检出能力，无法证明一般缺陷覆盖率。


## Independent discovery evaluation (route rubric v2)

The structured suite now records `discovery.json` per attempt and
`discovery_summary` in both standard and repeated-run reports. The route check
is observational: the existing coarse execution gate is recorded separately as
`route.worker_matches`. No private expected destination is sent to the router
or used to select/repair an Agent plan.

- **Route:** an unspecified write target must remain deferred, with a read-only
  discovery step immediately before its dependent mutation. A named tested
  module may be a discovery hint; a qualified symbol is not a file. The
  following test step must carry the correct subject.
- **Registration (conditional on valid route):** require the actual discovery
  receipt, correct implementation location (private case metadata) or a new
  permitted `tests/test_*.py` destination (any valid name), and matching tool
  trace with successful reads before the accepted receipt. Evidence prose
  alone is insufficient. Rejected attempts are counted without treating a
  later valid correction as failure.
- **Delivery link (conditional on valid registration):** the dependent step's
  changed artifacts must match the registration, and the independent workspace
  audit must observe those changes. This does not imply behavior correctness.
- **End-to-end discovery:** all three stages must pass. Missing observations
  remain unknown and are counted separately from known failures.

The existing hidden tests, paired execution and mutation controls remain the
independent **artifact correctness** rubric. The new metrics measure discovery
within this authored suite, not general repository search accuracy. A failed
route, valid registration but failed delivery, and valid discovery followed by
incorrect code are distinct outcomes. Report denominators are attempts, not
unique tasks; proposal/rejection counts cover valid-route discovery steps only.

To rescore an existing archived report without model requests (original reports
are read-only; the output must not already exist):

```powershell
.\.venv\Scripts\python.exe -m evals.dev_acceptance.discovery_eval --replay evals/reports/structured_repeat20x3_01/results.json --output evals/reports/discovery_rescore_new.json
```

The replay checks the frozen dataset identity and records the original report
hash. The new rubric version changes the suite/grader identity; regenerate
behavioral controls before another live run. Offline positive/negative evidence
controls and compact historical regressions are in `evals/dev_acceptance/tests/test_discovery_eval.py`
and `evals/data/discovery_eval_regressions.json` (the latter retains the recorded
path/evidence structure and replaces nonempty evidence prose with a marker).
