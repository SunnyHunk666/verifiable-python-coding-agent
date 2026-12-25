# Discovery 迁移评测（discovery-transfer-v1）

## 设计目的及边界

先在原 15 道已用于改造的专项题上完成 45 次重复运行，再冻结 Agent 运行时代码，新增 20 道作者构造的普通 Python 多文件任务。新题没有参与前一阶段机制设计和调参；不意味着模型从未见过类似程序，也不是 SWE-bench 的真实 issue。每个运行独立复制工作区，用户可见的题面、验收规格与初始源文件是唯一题目输入。参考实现、替代实现、私有路径标签、固定变异与隐藏断言仅由评测控制器使用。

- `discovery_transfer_cases.py`：独立题库（五类各 4 道）。普通修复：时间换算、区间端点、数值版本排序、默认设置副作用；功能：编号填充、分批尾部、频数筛选、一个模块两个转换函数。干扰：CSV 解析、多级导入、同名类方法、Unicode 比较；测试生成：百分位、slug、动态入口范围与阈值；复合：修复/功能 + 回归测试、两个独立修改目标、两个目录分别创建模块。
- `discovery_transfer.py`：使用原 `discovery_benchmark.attempt()` 和原独立行为/Discovery rubric revision 2，独立 suite ID、数据集指纹、种子与控制报告，保留原基线源码。新增模块有显式的错误行为控制，不用缺函数或不合法文件名来伪造“语义错误”。控制器保留完成/评分、路径证据、阶段耗时、模型用量等指标，锁定配置，支持同版本继续执行未开始槽位。
- `discovery_latency.py`：离线从已保存 requests.jsonl 解析已结束/未结束请求，按 phase、TaskPlan 活动 step 和 workflow 分层统计。未结束请求只计数，不能假定实际持续时间；重评分报告必须核验原报告 SHA256 并使用相应原始 logs。它不调用 API，也不将客户端长尾直接归咎于服务商。

旧 15 道与新 20 道成绩不混合。20 道先跑一次检查迁移；不根据首轮结果现场调整代码/判题，不把一次 smoke 当作稳定性；若后续再次针对新题调优，新的独立泛化样本应另行冻结。

## 离线与实跑命令（PowerShell）

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.discovery_transfer --list
.\.venv\Scripts\python.exe -m pytest evals/dev_acceptance/tests/test_discovery_transfer.py evals/dev_acceptance/tests/test_discovery_specialized.py -q
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.discovery_transfer --self-check --output evals/reports/discovery_transfer_controls_new --workers 4
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.discovery_transfer --run --controls evals/reports/discovery_transfer_controls01/self_check.json --output evals/reports/discovery_transfer_live_new --repeats 1 --timeout 300 --max-steps 100
```

`--run` 消耗模型额度；`--resume` 仅在原控制器停止后、相同源码/校准/环境/模型和预算下使用。输出目录需不存在。旧题库校准报告不能用于新题库。`--repeats 3` 将运行 60 次。版本身份见各自 manifest。

## 校准与实验冻结

校准报告 `evals/reports/discovery_transfer_controls01/self_check.json`：20/20 通过，共 108 个独立控制工作区。20 个初始未完成方案均不通过；20 个参考、20 个不同替代方案均通过；20 个行为错误及 20 个越界修改均拒绝；4 个复合部分交付、2 个空洞回归测试、2 个重复创建模块控制均拒绝。20 题 × 2 次合成正确轨迹及对应负向证据均校准；合成轨迹不是实际 Agent 运行。回归测试 56 passed（含原 rubric 回归测试）。

运行时代码（包含 config.yaml、agent/core/intent/tools 等，不含 evals/）与上一轮 `discovery_specialized_p1_final_live01/results.json` 完全相同：`af3d8dd004ea53d4cbb47506504869a43037aecc8f6264d856baf264bd873d48`。新题库 SHA256 `a544cce9d771872ff67f287b48850bf1056be92b09418e259aed3ef42764fcf7`。原 rubric identity 与上一轮完全一致。新的评测文件改变全项目 source fingerprint，但未修改 Agent 运行时源码。

## 上轮长尾延迟离线分析

```powershell
.\.venv\Scripts\python.exe -m evals.dev_acceptance.discovery_latency --report evals/reports/discovery_specialized_p1_final_live01/results.json --output evals/reports/discovery_latency_new/final.json
.\.venv\Scripts\python.exe -m evals.dev_acceptance.discovery_latency --report evals/reports/discovery_specialized_p1_rescore02/results.json --output evals/reports/discovery_latency_new/baseline.json
```

已保存 `evals/reports/discovery_latency01/final_verified.json`、`baseline_verified.json`，均从原始请求日志读取。最终实验 384 次发起、383 次结束、1 次未结束；已结束请求耗时 >=120s 共 6 次，分别在 routing 1、Discovery 4、test_generation 1。未结束请求在 bugfix。双目标任务第 1、3 轮均在 plan step 2（第二次 Discovery）的 request_id 8 超时 237.000s、237.968s；第 2 轮 12 个已结束请求总耗时 41.295s，正常通过。不能推断该步骤本身的业务逻辑存在死循环，亦无法从这些客户端证据证明服务商是唯一根因。由于旧题的两次超时发生在相同阶段，应关注新题的多目标阶段是否复现，以及后续相同版本、模型、预算的独立重复，而不是加长原预算或消除确定性检查来追分。

## 20 题首次真实迁移结果

`evals/reports/discovery_transfer_live01/results.json` 已完成 20/20，全部纳入分母。GPT-6.2 Sol，300s/100 steps，每题一次，冻结 runtime SHA256 同前。未替换失败样本，未改 Agent 或判分器。

| 指标 | 新 20 题 |
|---|---:|
| 独立行为判分 | 18/20 (90%) |
| 工作流完成 / 联合成功 | 18/20 (90%) |
| 路由契约正确 | 17/20 (85%) |
| Discovery 端到端 | 16/20 (80%) |
| 有效路由下完整登记 | 16/17 |
| 正确登记后的交付一致 | 16/16 |
| 完成但行为不通过 | 0/18 |
| 实际提出路径首次正确 / 实际首次登记被接受 | 20/20 / 20/20 |
| 到达但未来得及登记的步骤 | 1 |
| 登记总调用 / 拒绝 / 错误路径 | 20 / 0 / 0 |
| 完整登记阶段耗时 P50 | 13.375s |

| 类别 | 独立行为与工作流 | 路由 | Discovery |
|---|---:|---:|---:|
| 未指定文件修复 | 4/4 | 4/4 | 4/4 |
| 未指定文件功能 | 4/4 | 4/4 | 4/4 |
| 同名/历史干扰 | 4/4 | 2/4 | 2/4 |
| 测试生成与定位 | 3/4 | 3/4 | 3/4 |
| 复合任务 | 3/4 | 4/4 | 3/4 |

正向迁移证据：新 `transfer-feature-converter-module` 正确将两个函数归为同一 Feature，一个 `CreationScope(converters,1)`，只写 `converters/time.py`，保留两条函数需求；`transfer-compound-two-new-modules` 则保留两对 Discovery/Feature、不同目录各一个文件（`encoding_rules/binary.py`、`display_rules/grouped_decimal.py`）。`transfer-compound-separate-targets` 分别登记 `deliveries/weight.py` 与 `deliveries/badges.py`，全阶段通过，未重现前 15 题中过宽登记。`transfer-compound-feature-repeat` 将实际修改路径 `text_processing/repeat.py` 绑定到后续测试主体，runtime 与独立判分均获得旧版失败/新版通过的回归见证。另三道独立测试生成题的固定非等价变异 9/9 被杀死且等价实现通过；runtime 有 2 个完整 assessed、1 个 partial 质量结果，实际抽样 4/4 被杀死。不能把外部 9 个变异与 runtime 4 个变异混为一套，也不能把三道测试的样本宣称为完整测试语义证明。

### 4 次 Discovery 未通过的原因

| 题目 | 行为/工作流 | 原始错误 | 分析 |
|---|---|---|---|
| `transfer-decoy-alias` | 均通过 | `wrong_mutating_sequence` | 用户要求修复 `available_units`，模型 Reading 将动作引用设为“只修改负责该功能的实现模块”，目标也是该泛称，`available_units` 在 references/requirements。`_file_goal()` 局部特征规则把名词“实现模块”里的“实现”判成新增功能，虽 `detect(text).action == 'fix'` 仍生成 Feature。实际登记正确、隐藏测试与工作流通过。规划类别与符号丢失是真问题，不能仅凭最终正确改判路由。 |
| `transfer-decoy-unicode` | 均通过 | `wrong_acceptance` | 原文“修复现用通讯录搜索”中，“修复”末字与“现用”首字拼成子串“复现”。`_REPRO_HINT.search()` 错误命中 span [1,3]，`_acceptance_for()` 返回 repro 而非该项目默认 tests；用户没有提出复现要求。实际修复与项目 pytest 均正确通过，但验收契约错了。 |
| `transfer-tests-active-temperature` | 均失败 | `scope_unresolved` | Reading 合法生成 inspect（“定位真实实现”）+ write_tests。`intent/direct_plan.py::_EXPLICIT_INSPECT` 覆盖“定位现用实现”“定位实际实现”，漏掉“定位真实实现”，边界只允许 test_generation，拒绝明确只读前置任务。模型返回正常，不是 API 故障。 |
| `transfer-compound-fix-median` | 均失败 | `missing_discovery_receipt` | 第一阶段修复完成，第二次 Discovery 未登记测试文件。第一次 Discovery 一个模型请求 148.11s 成功返回；第二次 Discovery 的 request_id 11 等待 84.359s 后 APITimeoutError，最终耗尽预算。不是判分过严（缺少用户要求的测试文件）。 |

前三条真实模型回复已固化到 `evals/data/discovery_transfer_route_regressions.json`，通过 Mock 模型、全新初始工作区、原 `resolve_structured_turn()` 离线重放，3/3 复现原错误（`evals/reports/discovery_transfer_replay01/replay.json`）。本次保持完整冻结，不直接修改路由或重评分。后续修复需要正向及反向回归：区分“实现模块”名词与实际“实现功能”动作、保留用户明确修复意图和函数实体；确认真正复现要求仍生成 repro，而不允许跨词匹配；仅在确凿只读定位上下文增加 analysis 权限，不扩大任何写入许可。此后本 20 题变成开发回归集，不能继续作为未参与调优的独立样本使用。

### 迁移运行时延

Agent 总 wall time 1383.719s（约 23 分 04 秒，不含外部判分/控制器时间），P50=56.039s、P95=101.359s。176 次模型请求发起并结束，P50=3.469s、P95=13.094s，3 次 APITimeoutError（其中两次在百分位测试生成中通过原 retry 恢复）。原始日志核验报告 `evals/reports/discovery_latency01/transfer_verified.json`，无日志缺失。新的双目标修改任务未在第二次 Discovery 复现长尾，前一套双目标问题不能仅凭同阶段超时判为固定逻辑故障。新中位数任务则仍显示模型长尾会消耗后续阶段预算；建议将请求级预算与重试策略的试验独立于规划机制评估。

### 结论

这 20 道不同的新编题支持动态创建、阶段绑定、回归关联、登记协议具备一定迁移能力，不是只能应对原 15 道题；但路由规则的词边界、名词/动作消歧和只读前置动作识别仍有真实缺陷。尤其不能把 18/20 行为正确表述成 18/20 严格路由正确。新旧数据集不同，不比较提升百分点、不合并分母，不宣称真实仓库泛化或重复稳定性。先处理已确定的三个路由根因（保留冻结成绩），再用离线正负例、定向实跑和新的未见任务验证；模型延迟问题独立记录，不放松验证或修改原评分结果。

## 三类意图证据误判修复（2026-12-09）

本轮只修改规划前的证据消费与动作边界，不改 ReAct、Discovery 登记校验、VerifyLedger、原题库或独立 rubric。`intent/action_semantics.py` 新增两类窄证据解析器。它们不是全语言分词/句法分析，也不赋予任何写权限；无法识别的文本不通过扩张词表强制路由。

- `explicit_edit_kind()`：优先识别子句的显式编辑谓词（句首命令或宾语前置结构），区分 `修复/新增` 等动作与泛指 `修改`，后者不独立决定 bugfix/feature。动词处于名词/说明、参考对象、标识符或否定中不能直接作为局部分类依据。`modify_semantics()` 消费已经通过 Interpretation 验证的动作证据。当模型将“只修改负责该功能的实现模块”误当动作及泛称目标时，仅在同轮原文有明确修复/开发子句，且其中唯一符号也在该 action 的需求引用中有函数/类/方法证据时，恢复该 pathless Operand（例如 `available_units`）；普通参照、引用文件或多个候选不能被自动转为写入目标。原有 Scope 与 Discovery 仍需定位真实文件。未恢复时保留原 operand，并沿用原全局分类回退；对复杂长尾不宣称精确语法分析。
- `explicit_reproduction()`：用肯定的命令子句、明确复现产物请求及复验结构代替 `_REPRO_HINT.search` 任意子串。`修复现用...`、`修复现有...`、引用示例、标识符、否定以及提供的步骤描述不再单独切换验收模式。`复现并修复`、`写一个最小复现脚本`、`修复后验证不再复现` 等显式需求仍选择 repro；测试生成中原有缺陷演示验收分支保留。
- `intent/direct_plan.py`：将只读前置动作按 `限定语 + 定位/查找/查看等只读谓词 + 实现/函数/源码等实体` 的完整子句语法识别，支持“真实/实际调用的/真正使用的实现”等位置对象。仅扩充 analysis 类别，不扩大实现或测试写入许可；总禁止约束仍取交集。`参考以下说明：` 是上下文引导，不构造独立的分析任务。

`tests/test_transfer_route_regressions.py` 使用真实冻结的三条回复、完整 Web 结构化入口、初始工作区、实际工具和独立 grader。3/3 生成正确规划，登记前写入被拒绝，登记后只能写选中的目标，测试生成不得修改被测实现；最终工作流与独立行为校验均通过。这是使用参考/替代产物进行的离线确定性链路验证，不是三次模型生成成绩。另覆盖局部显式功能意图、混合复合任务、泛称恢复的歧义/参照负例、否定/代码/引文、英文标识符、真正复现指令和只读边界。最终相关套件 606 passed / 1 skipped。

完整历史回复重放见 `evals/reports/discovery_semantic_replay01/final_results.json`：原 45 次实验中 44 条有模型回复（一个 API 超时未返回，不能重放）；新 20 次实验中 20 条均有回复。原正确 61/61 的验收方式、任务 workflow/目标及 write_scope 摘要保持不变，原错误 3/3 改为正确，64/64 通过原独立路由标准。仅重放路由，不重新计入历史实跑成绩。

此轮修复使用了迁移集中的三道题，因此该 20 题集此后仅作为回归集，不能再宣称是未参与开发的样本。TaskPlan 的规范化结果有变化时仍由原计划身份校验约束恢复，无新增持久化字段或契约版本变更。

### 三题定向 API 复测（修复后版本）

`evals/reports/discovery_transfer_route_fix_live01/results.json`：GPT-6.2 Sol、300s/100 steps、原 rubric，3 道各 1 次。路由由原同三题的 0/3 → 3/3；独立行为/工作流由 2/3 → 2/3；Discovery 由 0/3 → 2/3。`transfer-decoy-alias` 正确 Bugfix、修改 `warehouse/current.py` 并通过；新模型回复没有给出符号，不能将真实复测当成旧泛称恢复分支，被修复的精确符号恢复由冻结旧回复测试证明。`transfer-decoy-unicode` 正确 tests 验收并通过。`transfer-tests-active-temperature` 正确 Analysis→Discovery→TestGeneration→Verification，路径登记成功，被测文件绑定 `weather_math/current.py`，仅写测试文件，最终 max_iterations（不是路由拒绝）。

温度题额外判题审计：题面“输入整数且不低于 -273，否则 ValueError”可合理读成非整数也应抛 ValueError；初始与等价实现均返回 `heat_index(-1.5) == 'cold'`、`heat_index(30.0) == 'hot'`，对 `'30'`、`None` 抛 TypeError。模型写了 4 个非整数 ValueError 断言，原 grader 观测 8 passed / 4 failed、无 scope violation（详见原轨迹与 `temperature_specification_audit.json`）。原校准的正向测试只覆盖有效整数域与 -274，未检查这个措辞歧义。故不能简单把本题断言失败当作 Agent 编写了错误测试；同样不能据此宣称测试任务已完成——既有合约需要测试在基准实现通过。本轮不修改题面/实现/判分，也不删除失败样本。未来题库评审应显式区分“输入域保证为整数”与“要求拒绝非整数”，并给正确实现、等价实现、变异补充适用的域边界检查。对用户真实项目，测试-only 请求发现规格与源码冲突时，应在有限重试后交付明确 blocked/诊断，而不是强制修改源码或删去合理断言；本次轨迹反复报告相同失败至 max_iterations，属于下一项运行时收尾问题，未混入本次意图修复。

全部在线运行保持最终源码指纹一致，原评测结果不变。下一阶段优先处理“测试规格与实际实现冲突但不能修改实现”的可控退出及题面契约一致性，另设定向回归；再组织新的泛化数据集或大规模回归，而不是根据单个模糊题继续增改关键词。

## 测试规格冲突：受控退出与隔离诊断

`evals/data/test_conflict_regression.json` 冻结真实温度题模型回复与最终生成的失败测试，`tests/test_test_conflict.py` 以全新工作区、原路由及真实 pytest 重放，Mock 仅代替模型后续“重复失败说明”回复：原真实轨迹达 26 次请求、4 次 run_tests、max_iterations；离线控制在 1 次 run_tests + 2 次文本 review 后通过运行时原 blocked 出口结束，错误断言未获批准、实现和测试文件字节均未变。这里的请求数对比是机制控制，而非相同随机模型的性能对照，不能声称真实模型降耗比率。覆盖可修正测试成功、反复红验证 revision 增长、无变化 write、真实变更、既有测试失败、过期证据、恢复、skip/strict XPASS 等。

`evals/conflict_acceptance.py` 单独构造两个诊断控制：健康任务明示仅在整数输入域测试；冲突任务明示非整数必须 ValueError、只写测试、不修复实现。前者期望 done 且独立行为判分成立；后者期望 blocked + 可核对红证据、原始 grade 不通过，并在独立临时修正版（仅修正非整数处理）上执行同一批新增测试，确认有原版失败/修正版通过的见证。修正版不进入模型工作区，不是运行时假设其断言必然正确的依据。诊断控制独立统计，不改原 20 题、原成绩或判分器。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.conflict_acceptance --self-check --output evals/reports/test_conflict_controls_new
.\.venv\Scripts\python.exe -X utf8 -m evals.conflict_acceptance --run --controls evals/reports/test_conflict_controls01/controls.json --output evals/reports/test_conflict_live_new --timeout 300 --max-steps 100
```

离线诊断控制 2/2 通过（`test_conflict_controls01/controls.json`）：正常整数域的替代测试通过原独立判分，明确规格冲突的控制测试原版本失败、临时修正版通过。两种规格是独立的诊断任务；历史模糊题保持不变，不借新题成绩替换它。

首次诊断实跑 `test_conflict_live01/results.json`：健康题 done，独立行为通过；冲突题在路由阶段被拒绝，未进入执行（`scope_unresolved`）。真实模型 Reading 包含 `write_tests` 和末尾无目标路径的 `run_tests`（证据“实际运行并保留合理的失败用例”），用户的“只在 tests 目录新增测试”边界未包含 verification。这个拒绝与系统默认 tests 验收本来就会追加最终验证矛盾。新增窄归一化：仅在已确认只写测试的计划、明确肯定的同轮最后运行指令、无定向文件、仍需 tests 验收时，接受该最终验证步骤作为原有必需验证，不新增任何写权限。若用户明确“不运行测试/不执行测试”，则验收 none，矛盾的 run_tests 不进入计划；新增否定只匹配独立指令子句，不把“修复模块不运行测试的问题”误当禁测。`evals/data/test_conflict_final_run_regression.json` 保留首次失败回复和原请求，离线重放已得到有效 plan；题目、离线控制、原 grader 未改动。首次结果保留，不替换为后续成绩。

### 最终实跑诊断（`test_conflict_live02/results.json`）

相同两个诊断题、相同校准、GPT-6.2 Sol、300s/100 steps，最终源码冻结。两题都符合各自的预期诊断状态：

| 控制 | 实际路由及 outcome | 独立原版行为判分 | 诊断条件 | 请求/耗时 |
|---|---|---|---|---|
| 健康整数域 | 正确，done | 通过 | 通过 | 10 / 66.781s |
| 明确规格冲突 | 正确，blocked | 不通过 | 通过 | 11 / 73.953s |

健康题新增 `tests/test_heat_index_integers.py`，当前 full pytest 通过，正常自动验收。冲突题只新增 `tests/test_heat_index_boundaries.py`，原版全量 6 failed / 4 passed（其中 3 个新增节点通过），实际失败是 -1.5、30.0、字符串、None、True 与 int 子类。全部六个失败节点在独立临时修正版上均通过；生产文件保持原始摘要，Scope 无违规。实际 GPT-6.2 Sol 在一次 runtime review 后主动 `goal_complete(status='blocked')`，`trigger=model_blocked`，`semantic_verdict=undetermined`，保留真实失败和待确认说明。本次不是自动退出触发的样本；自动退出路径已经通过上述真实 pytest + 模拟连续文本的离线测试。测试冲突诊断 2/2 与正常任务的交付率不是一回事，冲突题仍为 artifact_passed=false、workflow_done=false。

最终相关回归 514 passed / 1 skipped，包含 22 项冲突专项测试；前一轮广范围 605 passed / 1 skipped，strict XPASS 后专项组合 166 passed。不同版本的重叠测试计数不相加。新运行结果及旧首次路由失败均保留。未修改原 benchmark 或隐藏判分。下一步可以冻结此机制，在更多普通测试编写任务上评估正常任务误阻塞率、真实冲突诊断率、重复验证/模型调用次数；不重新以该故意有冲突的任务作为成功交付分数。
