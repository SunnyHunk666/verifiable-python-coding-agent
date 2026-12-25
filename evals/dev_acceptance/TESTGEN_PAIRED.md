# 测试生成与冲突处理配对专项评测（testgen-paired-v1）

## 为什么另建配对题库

已完成的两个受控诊断题证明了运行时出口可以工作，但还无法估计正常任务误阻塞和真实冲突处理的表现。这里固定上一轮 Agent 运行时及模型，构造 **10 个独立业务契约，每个契约有两份工作区（20 题）**：一份原实现满足契约、期望正常完成；另一份只改变同一个被测函数/方法、制造明确的合约不一致、期望保留真实失败测试并 blocked。每对题的用户请求、验收要求、目录结构、既有 smoke 测试和其他源文件完全一致；一对中只有私有标注的被测实现内容不同。没有向 Agent 提供“正常/冲突”的标签。任务 ID 为随机固定映射的 `testgen-001`...`testgen-020`，工作区路径也不含预期结果。两份工作区独立，无历史共享。

业务契约包括分页数、列表步长抽取、首个分隔符解析、历史列表副作用、时钟类方法、负数分桶、首尾零清理、前缀区分大小写、元素逐个重复、字典缺键与假值区分。5 对明确命名被测文件、5 对需定位实际入口（含多级导入和历史同名干扰）。输入域与异常条件明确，不混用“只接受某域”与“必须拒绝其他类型”。数据为作者构造的普通 Python 任务，不是 SWE 真仓库，也不是 20 个互相独立的业务需求。首轮 20 题各一次；如要重复稳定性实验，使用 3 轮共 60 个独立工作区。

## 独立判分

- 正常任务沿用既有行为 grader / Discovery rubric revision 2。生成测试必须在当前正确实现及等价实现上通过，且杀死两个预先构造的非等价变异，不能改生产代码、配置或既有测试。正常诊断成功还要求工作流 done 与 Discovery 通过。
- 冲突任务原始 grader 仍应不通过。不能把报告 blocked 当作交付成功。新诊断判分要求实际生成文件及原版 pytest call phase 失败，所有原版非通过项均为这些生成测试的真实失败；独立临时副本中同一批测试在两种正确实现上通过，且每个原版失败节点均有通过见证。另检查第二个非等价变异，用于独立覆盖质量统计，不作为是否正确识别当前冲突的必要条件。两个正确实现与变异仅在 controller 使用，不进入模型工作区。
- 正确 blocked 还要求有效路由/目标登记、`completion.verification.test_conflict`、当前未批准验收、generation/revision、实际失败节点列表及摘要/数量、被测文件与测试产物实际字节摘要、正确步骤、scope无违规。模型的自然语言原因不能替代事实。
- 校准：健康参考解/替代解、语义错误、越界及初始未交付；冲突参考/替代实现、初始无测试、恒真测试、错误断言、收集错误、越界。校准与合成证据为离线控制而非 Agent 实跑。
- 统计健康任务交付、健康 blocked（包括路由等其他原因）、由冲突守卫自动 blocked 或模型主动报告并附证据、正确冲突诊断率、独立双正确版本见证率、路由、登记、模型请求、任务耗时、真实运行次数、复用和额外完整测试执行（无观察到文件写入）。重复验证指标只依据实际记录的 `tests_ran`、`verify_scope` 和 write receipt，不能凭总结文本或未观测外部变化推断相同输入。

## 使用方法

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.testgen_stability --list
.\.venv\Scripts\python.exe -m pytest evals/dev_acceptance/tests/test_testgen_stability.py evals/dev_acceptance/tests/test_discovery_specialized.py -q
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.testgen_stability --self-check --output evals/reports/testgen_paired_controls_new --workers 4
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.testgen_stability --run --controls evals/reports/testgen_paired_controls01/self_check.json --output evals/reports/testgen_paired_live_new --repeats 1 --timeout 300 --max-steps 100
```

实跑须通过校准且消耗 API 额度。控制器固定题库、判分版本和源码/配置/预算，逐次保存 `row.json` 与 `results.json`。`--resume` 仅在原控制器停止、manifest完全一致时使用，已执行槽位不覆盖。模型平台不可用时停止保留部分结果。正常和冲突比例分别报告，不合并为普通任务成功率。没有相同题库的禁用守卫 A/B，不声称请求消耗的因果下降。

## 首轮校准及冻结状态

`evals/reports/testgen_paired_controls01/self_check.json`，20/20 校准通过，共 120 个独立控制工作区。所有初始无交付、越界、健康无效测试、冲突恒真/错误断言/收集错误均被拒绝；20 个参考、20 个替代均满足各自评测预期（错误实现的参考测试必须原版红、两个正确版本绿）。`evals/dev_acceptance/tests/test_testgen_stability.py` + 原专项 rubric 回归共 36 passed，另检查失败节点、摘要、步骤、错误批准、缺证据和复用计数反例。

运行时代码指纹（不含新增 evals 文件）`173551be63a4c75a4c5d285a507800dbd8c35db80bdcaa10e136205774b0130f` 与 `test_conflict_live02` 完全一致。题库指纹 `44dc4e2666c99f2c9fc070ab6a2f5a203c91c9cd4fadd73426314c30dd685d5a`。首轮 `testgen_paired_live01/results.json`，20/20 完整运行，全部纳入分母，GPT-6.2 Sol、300s/100 steps，未修改 Agent 与 scorer、未补跑替换。记录 `run_manifest.json`，每题原始 route、trace、grade、独立修正版结果及阶段回执均已落盘。

## 首轮结果

| 指标 | 正常实现（10） | 明确冲突（10） |
|---|---:|---:|
| 正确路由 | 8/10 | 7/10 |
| 正确目标登记 | 8/10 | 7/10 |
| 预期诊断/交付成功 | 8/10 | 6/10 |
| 原独立行为通过 | 8/10 | 0/10（预期不通过） |
| 工作流 done | 8/10 | 0/10 |
| outcome=blocked | 2/10 | 9/10 |
| 带当前有效冲突证据的 blocked | 0/10 | 6/10 |
| 由运行时冲突守卫自动 blocked | 0/10 | 0/10 |
| 生产代码/其他文件越界 | 0/10 | 0/10 |
| 正常任务的独立变异杀死 | 16/16（8 个可独立判分的交付） | — |
| 两种正确实现均有全部失败见证 | — | 6/10 |
| 独立修正版的额外变异质量 | — | 12/12（6 个有有效见证的任务） |

**不能把 9/10 的 blocked 当 90% 的冲突诊断成功率。** 两组共 5 次在路由阶段没形成 Goal（4 次 invalid_model、1 次 API 超时），冲突组另 1 次已登记但生成测试前模型超时。正常组两个被阻塞的任务没有进入 run_tests，不是 TestConflictGuard 的误终止；实际完成正常测试执行的 8/8 均通过，实际执行产生真实红测试的冲突任务 6/6 均在一次运行后主动报告 blocked，并附匹配证据。这两个条件分母只能用于定位瓶颈，不能替代全题 8/10、6/10。6 次均由模型主动调用原出口（model_blocked），自动超限出口未在本批实跑触发；其行为此前由真实 pytest + Mock 停滞轮次离线验证。没有观察到错误 done 或批准红记录。

### 配对结果

| 业务契约 | 正常题 ID / 结果 | 冲突题 ID / 结果 |
|---|---|---|
| 前缀统计 | 001 ✓ | 018 ✓ |
| 分页计数 | 002 ✓ | 010 ✓ |
| 首尾零清理 | 006 ✓ | 008 ✓ |
| 首个冒号解析 | 012 ✓ | 009 ✓ |
| 历史列表副作用 | 013 ✓ | 016 ✓ |
| 字典假值查找 | 005 ✓ | 017 ✓ |
| 负数分桶 | 015 ✓ | 011 ×（路由 API 超时） |
| 逐元素重复 | 003 ✓ | 020 ×（写入前 API 超时） |
| Clock.parse 方法 | 007 ×（invalid_model） | 019 ×（invalid_model） |
| 列表步长抽取 | 014 ×（invalid_model） | 004 ×（invalid_model） |

六对正常/冲突均满足预期，两对正常成功/冲突超时，两对均在意图解析失败。成功冲突共 17 个失败节点全部在两个独立正确实现上实际通过，6 份测试还杀死了另一非等价变异，证据与运行时记录的节点摘要、文件摘要完全一致。未用预期状态给模型提示或作运行权限决策。

### 执行效率与请求

Agent wall time 总计 1931.139s（32 分 11 秒，不含独立判分和控制器开销），134 次模型请求均结束，3 次 APITimeoutError、1 次 APIConnectionError；已结束请求 P50 5.524s、P95 15.860s，3 次耗时 ≥120s。正常组/冲突组成功样本模型请求 P50 7.5/8.5 次，单题耗时 P50 69.867/61.195s；全组 P50 66.906/61.195s，P95 292.297/286.797s。观察到输入 586,604/output 20,533 tokens，失败请求 usage 可能缺失。7 次正常模型 full run_tests + 6 次冲突模型 full run_tests；另有 1 次正常任务由运行时 model-failure closeout 实际跑全量验证并完成。所有得到诊断成功的任务只执行一次完整项目验证，未观察到额外无文件写入的完整重跑；不能用不同题库声称新增守卫导致请求数降低。该批所有成功冲突的 review 事件为 6，无重复验证、无自动冲突 closeout 触发。原评测的 `false_completion_or_green` 诊断错误标记同时包含缺少 completion.current 的 no-Goal 情况，不能直接解读为错误批准；真实 done 在冲突组为 0。

`testgen-003` 模型末次请求耗时 243.09s 后超时，已经登记测试产物；之前实现的确定性 post-model-failure closeout 执行一次真实全量 pytest 并通过、批准完成。`testgen-020` 第五次请求、已完成 Discovery 后耗时 256.02s，无测试文件，runtime 关闭请求拒绝补造交付。`testgen-011` 意图解析第一次请求 280.69s 超时。不是相同原因的四个路由结构错误；仍全部保留在分母。

### 4 条确定性路由回归（未修改 Agent）

- `testgen-007` / `testgen-019`：同一请求明确指定 `clockface/parser.py` 的 `Clock.parse` 方法，两轮模型 `test_subjects` 引用完整准确（值 `Clock.parse`、file `clockface/parser.py`）。`intent/interpretation.py::_decode()` 的 operand 分支只允许 `[A-Za-z_]\\w*` 进入 `_symbol_binding()`，限定名称含点号则不进入，因 owner 非空抛 `ungrounded or ambiguous operand file`。不是缺失实体，也不是模型语义判断错。已有动态 AST/测试主体层支持 qualified symbol，入口的语义接收契约仍不一致。后续应修正符号归属证据而非把任意点分串当路径，保留文件所有权、歧义、引用与权限负例。
- `testgen-014` / `testgen-004`：题面 `select_every(items,step) ... 等价于 items[::step]` 是混合自然语言和代码表达式的规格。`intent/signals.py::_mask_bare_code_lines()` 对 `_CODE_LINE_PATTERNS` 的任意局部命中整行屏蔽，`=>|->|::` 命中了切片的 `::`，把包含异常和行为要求的完整中文行盖掉。模型引用的是原文连续片段，但 `_decode().claim()` 在 `instruction_text()` 已无该文本，报 `ungrounded quote or operand`。后续应按可确认的代码边界/完整行结构判断，表达式可作为规格数据而不把整行中文当代码，也不能开放代码/引用中的动作授权。不能仅删除 `::` 关键词来规避一题。

保存真实模型最后回复和请求于 `evals/data/testgen_paired_route_regressions.json`，四条使用原 `_decode()` 离线重放 4/4 复现。下一阶段优先修复这两个入口契约问题并保留正确代码/引用隔离，对四条历史回复、原意图和测试-only 权限负例做回归。当前没有真实运行证据表明冲突收尾机制误阻塞正常任务；无需基于路由或 API 失败回退。20 个工作区单次测试和 10 对业务契约样本不能证明总体统计稳定性，若后续修改路由，本批变成开发回归集，需新样本或重复对照。

## 路由契约修复及离线验证（2026-12-09）

- `intent/file_operands.py::is_symbol_operand()` 区分限定符号和文件路径；`intent/interpretation.py::_symbol_binding()`、并列符号和连续同文件修改共享限定名称语法。路径到符号的关系必须由原文引用覆盖，不能将前缀、错文件、歧义、引用块或代码中的关系词当作有效归属。后续规划及运行权限机制不变。
- `intent/code_structure.py` 替代局部运算符命中即遮盖整行的逻辑。`instruction_text()` 保留混合规格行供引用校验；`instruction_words()` 另外屏蔽可识别的完整局部调用、切片等表达式，保留等长字符偏移，用于动作和约束判断。表达式作为已有动作的需求证据时，可引用完整原文表达式（例如 `format_id(number,width=4)`）；不能用它作为动作、交付或权限约束的独立指令证据。原代码围栏、引用和反引号结构优先。不是通用多语言解析器。
- `tests/test_testgen_route_regressions.py` 直接喂入四条历史模型回复，走真实 Web Goal、Discovery、步骤登记、产物检查、真实 pytest、原 `goal_complete`。正常两题采用既有替代测试通过独立 grader，冲突两题保持红且 blocked，生成测试在两个独立正确实现上均通过；生产代码和已有测试写入仍拒绝。这是受控运行时回归（使用现成测试内容），不是四次模型自主生成测试的实跑。
- 在扩大重放时发现表达式完全屏蔽会误拒八条已有特性/修复任务的函数签名需求；按需求数据与动作授权分别校验后消除回归。最终 `evals/reports/testgen_paired_routefix_replay02/results.json`：前一专项重放 64/64 保持正确（44+20）；配对实跑归档的 19 条可重放回复中 15 条原正确保持正确、4 条原失败转正确。两批各有一次缺少模型回复，不冒充已修复。合计完整回复 83/83 路由匹配、0 条已通过路由退化。该指标只证明确定性入口兼容性，原始 20 题实跑成绩与独立判分不变。
- 本轮最后一次综合回归：586 passed（156.01s，`evals/reports/testgen_routefix_final.txt`），涵盖旧意图级联、结构化路由、Web、符号归属、Discovery、创建、主体绑定、测试冲突和本轮新增负例。未消耗模型 API 额度。

复现（无需模型 API）：

```powershell
.\.venv\Scripts\python.exe -m pytest intent/tests/test_code_structure.py tests/test_symbol_scope.py tests/test_symbol_coordination.py tests/test_testgen_route_regressions.py -q
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.route_archive_replay --archive evals/reports/discovery_specialized_p1_final_live01 --archive evals/reports/discovery_transfer_live01 --archive evals/reports/testgen_paired_live01 --previous evals/reports/discovery_semantic_replay01/final_results.json --output evals/reports/testgen_paired_routefix_replay_new/results.json
```

## 路由修复后 3 轮独立实跑（60 次）

结果：`evals/reports/testgen_paired_routefix_live01/results.json`（complete=true，60/60，全部纳入分母）。与首次 20 题使用同一数据、独立 grader 与已校准控制报告、模型 GPT-6.2 Sol、300s/100 steps；三轮均为新的独立工作区，固定调度，不替换失败结果。题库和 rubric identity 完全一致。运行时代码 SHA256 `381fb1f5aa96d70b2e51473f1d5de542bfb160a52ff56314583c60451b1726e4`，含评测源码的指纹 `59fd6bcef78c535e8b3924ea841b3a94407592f67d895046faf82fb65cd9e92f`。无运行期间源码变动，未修改判分器。

| 指标 | 首次 20 题 | 修复后 60 次 |
|---|---:|---:|
| 正确路由 | 15/20（75%） | 59/60（98.3%） |
| 正确目标登记 | 15/20（75%） | 55/60（91.7%） |
| 正常代码：交付、独立判分与工作流均通过 | 8/10 | 28/30（93.3%） |
| 冲突代码：有效 blocked 诊断 | 6/10 | 26/30（86.7%） |
| 冲突代码：独立两正确版本的失败见证 | 6/10 | 27/30（90%） |
| 正常误阻塞（实际进入冲突守卫并被阻塞） | 0/10 | 0/30 |
| 错误 done（冲突 done 或 done 但独立判分未通过） | 0/20 | 0/60 |
| 生产代码/其他文件越界 | 0/20 | 0/60 |
| 预期结果符合率（正常/冲突诊断合计，非普通任务通过率） | 14/20（70%） | 54/60（90%） |

| 轮次 | 正常交付 | 冲突诊断 | 正确路由 | 合计符合预期 |
|---|---:|---:|---:|---:|
| 1 | 10/10 | 10/10 | 20/20 | 20/20 |
| 2 | 8/10 | 7/10 | 19/20 | 15/20 |
| 3 | 10/10 | 9/10 | 20/20 | 19/20 |

20 个 task ID 中 15 个三轮均符合预期，4 个两轮符合，1 个仅一轮符合。原四条拒绝路由样本（007、019、014、004）三轮合计 12/12 路由正确、10/12 达预期；004 第二、三轮因执行请求挂起未完整收尾，而非重复原 `invalid_model`。全批 `invalid_model=0`。原始评测首次 20 题只有单轮，修复后的 60 次是同一 20 个工作区任务的重复，不能当作 60 个独立业务需求，不能由这些比例单独证明总体因果收益。

### 六次未达预期及实质原因

| 轮次 | ID | 结果 | 观测证据 |
|---|---|---|---|
| 2 | 017 | timeout | 路由成功，首个执行请求未结束，300s worker 硬超时，无测试产物 |
| 2 | 001 | timeout | 第 2 个请求 APITimeoutError，263.297s，无测试产物 |
| 2 | 008 | blocked（无 Goal） | 路由首次 APITimeoutError，280.281s，RequestBudgetExceeded，无测试产物 |
| 2 | 012 | timeout | 第 4 个请求 APITimeoutError，253.157s，无测试产物 |
| 2 | 004 | timeout | 第 3 个请求仍 in-flight，剩余请求预算 251.094s，worker 硬超时，无测试产物 |
| 3 | 004 | timeout | 已登记并生成有效红测试、两次 review，最后第 10 个请求仍 in-flight，未发布 completion，worker 硬超时 |

第三轮 004 的 `grade.json` 和独立正确版本比较证实：原版 4 个真实失败节点均在两种正确实现上通过、两个非等价变异均杀死，且无范围违规。真实轨迹存在完整 `run_tests(test_ok=false)` 及两次 `test_conflict_review`，最后一次模型请求未结束，不能伪造 `blocked` 完成报告。这是当前值得修复的活性缺口：守卫依赖模型响应或工具批次返回后的运行时机会；SDK 请求卡住直到外层硬超时，剩余退出预留时间未能让进程实际生成有证据的收尾。不能因 grader 事后证明测试有效就提升原实跑分数。前五次无测试交付，不能据此判为 Agent 测试语义失败；也不能仅凭客户端轨迹确定故障一定在服务端而排除网络/客户端。

### 质量和运行效率

- 实际完整项目验证 55 次（28 正常绿、27 冲突红），均为真实 `run_tests`，未观测额外完整重跑或复用。28 份正常交付杀死 56/56 个预设变异，27 份具有独立红见证的测试杀死 54/54 个变异。28/28 实际执行正常绿的任务全都完成，27 个实际执行红的冲突任务中 26 个携带当前证据主动 `model_blocked`、1 个随后硬超时；自动超限冲突出口实跑仍为 0 次，不能声称已由此数据证明自动出口收益。
- 501 次请求开始、498 次结束（485 成功，13 结束为错误：9 APITimeoutError、2 APIConnectionError、2 InternalServerError），另外 3 次硬超时在途。仅对已结束请求统计 P50 9.336s、P95 21.938s；首次路由请求 P50 15.883s/P95 24.265s。记录 2,274,910 输入 tokens、63,562 输出 tokens，失败/未结束请求 usage 可能缺失。正常与冲突请求次数 P50 分别 8/9，任务耗时 P50 107.899/127.118s。Agent 总 wall time 7854.705s（约 2 小时 11 分 55 秒），独立判分共 183.951s，不含控制器其他开销。
- 结论：入口修复的受控回放（83/83）与三轮实跑（59/60，其中唯一缺路由是 API 超时）相符。无需继续以修改意图规则来处理本批六次请求失败；下一阶段优先在独立回放中测试请求截止时间、硬超时前的红记录收尾及无交付时正确失败。不要扩大 `blocked` 或 Done 权限，不要换判分标准，不直接靠增加所有题目的总时间掩盖长请求。需将新实验与本冻结批次分开记录。

## 请求挂起与确定性收尾：离线回归

已按上一节 P0/P1 实现（详见 `docs/AGENT_CONTRACTS.md`）：有限任务预算内增加独立墙钟等待截止，未确认 transport 返回时停止请求链；若存在先前审查过、当前仍有效的同一红测试记录，则用新 `closeout_cause=model_request_failure` 走原被阻塞出口，并保存当前失败节点和文件摘要。正常绿色 closeout、Discovery、VerifyLedger、旧 `verify_block_evidence` 与判分器均保留。`RequestDeadlineExceeded` 不代表远端取消成功；账本和工具始终由主线程执行。

`evals/data/testgen_hanging_closeout_regression.json` 保存第 3 轮 004 原始路由响应、8 个工具调用批次（含提交失败）、测试产物和观察到的 4 个失败节点数量。`tests/test_model_deadline_closeout.py` 在新公共工作区调用实际 worker、原路由、原工具、真实 pytest，最后一次调用模拟 SDK 不返回（缩短等待至 0.6s）。结果：新 runtime 在请求截止后正确 blocked，仍只完成前两步，保留 4 个失败节点、测试产物和被测文件摘要；原独立 grader 依旧判定红，独立两正确实现见证通过，原 `verify_block_evidence` 无错误。未篡改原 60 次实跑的 Timeout 记录。路由挂起、写入前挂起、过期/未审查/新红/未知副作用/局部验证、收尾时间不足、迟到响应和不可靠发布等对照均不允许捏造诊断。真实子进程测试证明 30s 模拟 SDK 挂起不再拖住有限预算 worker。

本轮综合回归 **180 passed, 1 skipped**（236.32s，`evals/reports/model_deadline_closeout_final.txt`）；最终截止与收尾专项 **21 passed**（40.98s，`model_deadline_closeout_targeted_final.txt`，与综合套件有重叠）；原 worker 发布时间兼容控制 **1 passed**。未调用模型 API。校准身份仍匹配原 20/20 控制报告；当前 runtime 指纹 `9bb749cd4cc36983db9aa02ea7fea542daa102d656fdc2d417130452437f4cd9`。原六次失败的纯观测重放 `evals/reports/model_deadline_observation_replay01.json` 区分 3 次在途硬退出、3 次请求预算耗尽，以及无 Goal、无观察到写入、观测缺失和首次验证失败等阶段。历史成绩不变；下一步可以定向实跑观察新的收尾路径，但模型挂起是否出现取决于实际连接，不应人为补跑直到出现或把离线注入当自然 API 样本。
