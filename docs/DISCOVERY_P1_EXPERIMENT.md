# Discovery P1 专项重复实验（2026-12-08）

## 冻结实验与复现

- 题库：`discovery-specialized-v1`，15 道作者构造的小型多文件 Python 任务 × 3 轮，固定 seed 20261208；45/45 均已完成测量。独立工作区，无共享任务状态。
- 模型：`gpt-6.2-sol`；每题 300 秒、100 max steps，禁止 fallback/auto commit。
- 原始报告：`evals/reports/discovery_specialized_p1_live01/results.json`（保留原始源码、题库、配置指纹及每题轨迹）。
- 最终报告：`evals/reports/discovery_specialized_p1_rescore02/results.json`（rubric revision 2，校正 Windows 路径格式及非 Discovery 自动验收边界；记录原报告 SHA256；不重跑模型、不更改原报告或行为判分）。
- 总 Agent wall time 2,801.625 秒（约 46 分 42 秒，不含独立判分等控制器开销）；单题 P50 57.438 秒，P95 132.078 秒。388 次模型请求，2 次 APIConnectionError 记录，没有超时任务；1,757,125 观测输入 token、40,347 观测输出 token，报告缓存命中率 85.80%。

## 结果

| 指标 | 通过/分母 | 比例 |
|---|---:|---:|
| 独立行为判分 | 36/45 | 80.00% |
| 工作流完成 | 35/45 | 77.78% |
| 两者均成功 | 35/45 | 77.78% |
| 路由正确 | 35/45 | 77.78% |
| 路由正确后的目标登记 | 33/35 | 94.29% |
| 正确登记后的交付一致 | 33/33 | 100.00% |
| Discovery 端到端 | 33/45 | 73.33% |

15 道题为重复测量的主体，不能把 45 次运行当成 45 道不同题。Discovery 三轮全成功 10/15、混合 2/15、三轮全失败 3/15；行为判分三轮全成功 12/15、全失败 3/15。

| 分层 | 路由 | Discovery 端到端 | 联合交付 |
|---|---:|---:|---:|
| 未指定文件修复 | 9/9 | 9/9 | 9/9 |
| 未指定文件功能开发 | 8/9 | 8/9 | 8/9 |
| 同名/历史干扰文件 | 9/9 | 9/9 | 9/9 |
| 测试定位 | 6/9 | 6/9 | 6/9 |
| 复合任务 | 3/9 | 1/9 | 3/9 |

## 探索效率（35 次有效路由，38 个实际活动 Discovery 步骤）

- 首次提出的目标符合题目路径规则：36/38；首次 complete_task 提交被运行时接受：1/38。二者是不同能力。
- 登记调用 76 次、拒绝 38 次、错误目标提议 4 次；平均每步 2 次登记、1 次拒绝；35 个步骤的首次登记含非空 `artifacts` 且被拒绝；38 次拒绝中 36 次为通用登记参数检查，2 次为没有在当前阶段读取提出的实现文件。
- 成功 read 79 次（平均 2.08 次/步）、失败 0；读取必需文件 36 次、辅助文件 43 次，其中明确 legacy/examples 干扰文件 2 次；辅助读取可能是定位所需入口/现有测试，并不等于浪费。ls 22 次；这些是特定工具调用统计，不是所有搜索操作的总数。
- 完整观测登记阶段：38/38，墙钟 P50 20.399 秒、P95 39.016 秒（含模型请求、工具、重试，不含意图路由及后续修改）。其中独立登记正确的 36 步 P50 20.813 秒。

## 真实问题与修复优先顺序（本轮只测量，未修改 Agent 核心逻辑）

1. **动作边界规则错误拦截合法复合请求及只写测试时的定位请求。** `discovery-compound-fix-regression`、`discovery-compound-feature-regression` 和 `discovery-tests-active-score` 各 0/3，均在路由返回 scope_unresolved，无文件修改。前两题 `intent.direct_plan.extract_action_boundary()` 对“仅修改实际实现并在 tests 目录新增回归测试”生成 `allowed={'test_generation'}`，排除了用户明确要求的实现操作；后一题生成同样边界，模型 Interpretation 明确包含 inspect（定位现用实现）和 write_tests，`boundary.check` 排除了只读分析。应为合法复合并列动作进行原子限制提取，保留只读调查前置步骤，同时不扩大未授权的写入动作。真实归档 9 次，可先离线重放修复，不浪费 API。
2. **Discovery 的 tool contract 与通用提示冲突。** `agent/create_agent.py` 向所有活动任务步骤提示 `complete_task(step_id=..., artifacts=[...])`，紧接着为 Discovery 提示 write_paths/evidence。而 `agent/contracts.py::make_complete_task_tool` 在 Discovery 时拒绝非空 artifacts。首次提出目标正确率 94.74%，首次接受率却仅 2.63%，表明首要瓶颈不是搜索能力，而是接口语义。优先消除阶段提示冲突，给出准确拒绝原因及下一合法调用；保留确定性只读、读取证据和精确路径校验。
3. **多阶段目标过宽。** `discovery-compound-two-targets` 三次行为均通过，但第 1、2 轮在第一阶段同时登记 `orders/price.py`、`orders/labels.py`，第二阶段再登记 labels；Discovery 仅 1/3。可以利用 TaskPlan 当前目标符号和 AST 定位证据约束主目标，不应一律限制为一个文件（可合法修改多个依赖文件的任务另有需要）。
4. **动态创建重复步骤。** `discovery-feature-new-helper` 第 3 轮独立行为判分通过、工作流 blocked，因为 Interpretation/规划把目录 helpers 和目标函数 normalize_label 当成两个独立的新建动作；两个 Discovery+feature 请求都要求创建新文件，与“只新建一个模块”矛盾。应按原始语义需求区分目录提示、模块目的地、符号，将同一产物的重复要求合并，不能扩大写权限或静默跳过验收。

## 测量层的真实缺陷（已修正）

- Discovery 注册采用 POSIX 相对路径，Windows 上实现步骤的 changed_artifacts 使用 `\\`，旧比较未归一化，误判合法交付。现在仅对回执中的路径分隔符做归一化并检查 canonical path，非法绝对路径/父路径仍拒绝。
- 最终 Verification 可能在工具 wrapper 之外自动推进，旧时间线将后续非 Discovery 推进误作整个时间线无效。新版仅标记受到边界缺失影响的 Discovery visit；已精确观察到的登记时间仍有效。
- 原始运行期间未改评测源码。使用 `discovery_replay` 对冻结原始轨迹单独生成新版报告；35 条记录有 Discovery 状态或子指标改动，独立行为成绩、任务结果、原 API 消耗全部不变。后续可用不同合法路径与自动最终验证回归测试防止重复误判。

上述结论仅限本专项题库。后续应先修复已复现的 P0/P1 缺陷，使用相同数据集、模型与预算复测，并用新的未见任务校验泛化能力，不根据单一平均通过率继续堆叠架构。

## P0 修复与定向验证

于同一题库上先修复上述前两项，不改变隐藏行为判分器、Discovery 判分标准、路径保护、变更记账或 VerifyLedger 闸门。

- `intent/direct_plan.py`：将明确的实现写入范围和正向测试生成组合识别为两个许可类别；仅在显式只读定位请求存在时加入 analysis；独立禁止项仍通过交集生效。规则/结构化路径使用同一边界逻辑；引用内容和测试关键词不能单独授权实现修改。
- `agent/create_agent.py`：Discovery 不再收到当前步骤 `artifacts=[...]` 的通用提交指令，明确 `write_paths` + `evidence`、省略 artifacts/require_passing_tests，只登记下一步需要的路径。最终验收提示移至交付阶段。
- `agent/contracts.py`：静态 complete_task 描述明确区分登记与交付；非空 artifacts、缺 write_paths、缺 evidence、提前请求 passing tests 的拒绝原因分别记录；阶段推进回执给出下一阶段合法调用形状，守卫不放宽。
- `evals/data/discovery_p1_boundary_regressions.json` 固化 9 条真实失败模型回复；`tests/test_discovery_p1_p0_fixes.py` 使用 Mock 模型离线回放同一公开请求、同一回复，9/9 形成正确 deferred Goal；权限负例、提示与工具回执测试覆盖。
- 相关回归套件：353 passed / 1 skipped。原 `discovery_specialized_p1_controls02` 校准记录仍有效。

定向实跑：`evals/reports/discovery_p1_p0_live01/results.json`，GPT-6.2 Sol，原预算 300s/100 steps。仅 4 题各 1 次，属于 smoke（非完整 45 次对照实验）：3 道此前三轮稳定路由失败的题 + 1 道普通路径未知修复。

| 指标 | P0 定向复测 |
|---|---:|
| 路由正确 | 4/4 |
| 独立行为判分 | 4/4 |
| 工作流完成 | 4/4 |
| 首次提出路径正确 | 6/6 步 |
| 首次登记被接受 | 5/6 步 |
| 登记尝试 / 拒绝 | 7 / 1 |
| 因非空 artifacts 被拒绝 | 0 |
| Discovery 端到端 | 1/4 |

后三道失败不是原 P0 拦截问题：两道复合题的第二个 Discovery 仅读取入口或已有测试，未在当前阶段读取实际被测实现；评分题的测试 Discovery 仅读取入口 `app.py`，未读 `scores/active.py`。三个任务的行为判分与工作流均通过，但独立 Discovery 判分忠实保留缺失的目标读取证据。当前运行时允许未绑定 TestSubject.file 的测试发现只用任意 Python 文件读取作为最低证据。下一阶段应将真实实现路径沿 TaskPlan/PlanProgress 传播到关联的测试步骤，解决动态 subject 绑定及证据链；不能为了提高指标降低独立判分要求，也不要将这次小样本 5/6 与全基线 1/38 当成严格统计消融结论。

## 动态测试主体绑定与复测

P0 后三条 Discovery 证据失败已固化为 `evals/data/discovery_p0_subject_regressions.json`。改动只针对动态测试主体与关联验证，不改变独立判分规则或冻结题库。详见 `docs/AGENT_CONTRACTS.md` 的契约版本 8 说明。

- 修复/开发步骤的唯一符号与后续测试主体建立 `related_steps` 关系，不在意图阶段猜测路径。实现 Discovery 登记、真正变更回执及 pre-edit snapshot 共同绑定实际路径。
- 测试 Discovery 必须实际读取被测定义。AST 排除只有 import 的入口和现有测试；有同名候选时要求显式、已验证的 subject_paths。读时摘要、登记时摘要和提交时摘要构成版本约束；未完成阶段读取证据不通过 checkpoint 恢复，绑定不授予实现写入权限。
- 动态主体正式接入原有双版本验证、测试交付、mutation/coverage 观测和恢复校验。独立评分不放宽。

实际同题定向复测为 `evals/reports/discovery_dynamic_subjects_live01/results.json`，GPT-6.2 Sol、300s、100 steps。三道题各一次，不是总体 45 次复测。

| 指标 | P0 后同三题 | 动态主体绑定后 |
|---|---:|---:|
| 路由正确 | 3/3 | 3/3 |
| 独立行为判分 / 工作流完成 | 3/3 | 3/3 |
| Discovery 端到端 | 0/3 | 3/3 |
| 首次登记成功 | 4/5 | 5/5 |
| 登记尝试 | 6 | 5 |
| 登记阶段 P50 | 23.45s | 14.75s |

| 任务 | 已绑定的实际源码 | 正式运行证据 |
|---|---|---|
| 摘要条数功能加回归测试 | reports/limits.py::take_rows | structured pair `distinguishes_change`, reverted_files=[reports/limits.py] |
| 去重修复加回归测试 | text_tools/words.py::unique_words | structured pair `distinguishes_change`, reverted_files=[text_tools/words.py] |
| 现用评分入口测试 | scores/active.py::clamp_score | 动态质量 `assessed`，抽样 1 个变异被杀死，目标语句覆盖观测存在 |

自动化验证覆盖原有命名主体、复合计划、旧/新双版本测试、checkpoint、路径/同名/过期证据负例。动态关联要求唯一可验证的计划符号；未明确符号或有多个可能的前序实现时，不会凭顺序强行建立双版本关联。同名独立候选的语义选择仍需上下文证据和独立评测。接下来剩余 P1 项为多阶段写入范围过宽、同一创建任务重复 Discovery/Feature；本轮不混入这些改动。

## 多阶段写入范围绑定复测

新增 `agent/planning/stage_scope.py`，详见契约文档版本 9。守卫只使用当前 TaskPlan 符号、实际成功读取的源文件摘要、AST 定义与方向一致的静态 import 链，不使用题库私有路径或模型解释作为授权依据。

原始错误回执（两轮）与路由模型回复固化于 `evals/data/discovery_stage_scope_regressions.json`；离线执行真实工具，两个错误 `[orders/price.py, orders/labels.py]` 均被拒绝，且游标保持在只读发现步骤；只登记 price 后可编辑 price，labels 仍拒绝。反向阶段也不能将已完成的 price 再登记进 labels 步骤。合法多文件、只修改辅助文件、同一文件包含两个计划符号、未定义新符号与语法错误、同名断开定义、损坏回执和过期读取均有测试。静态导入链不能证明业务必要性，不能据此声称对同文件内的其他函数也做了写入隔离。

实际复测 `evals/reports/discovery_stage_scope_live01/results.json`，同一道 `discovery-compound-two-targets`，GPT-6.2 Sol，300s，100 steps，重复 3 次。前后均使用同一冻结题库和同一独立 rubric revision 2，原始 P1 对照还包含之后的 P0/主体绑定等改动，不能当作仅 stage_scope 单因素消融。

| 指标 | 原 P1 同题三轮 | 本轮同题三轮 |
|---|---:|---:|
| 独立行为判分 / 工作流完成 | 3/3 | 3/3 |
| Discovery 端到端 | 1/3 | 3/3 |
| 首次路径提议正确 | 4/6 | 6/6 |
| 首次登记成功 | 1/6 | 6/6 |
| 登记尝试次数 | 11 | 6 |
| 登记阶段 P50 | 14.06s | 11.36s |

三轮均为 step0→`orders/price.py`，step2→`orders/labels.py`；6 个回执均有 anchored 证据，6 次成功登记，0 拒绝，0 错误目标提议。旧失败不是本轮用规则改判，而是在运行时阻断、重新执行生成所得。后续剩余明确缺陷：新建同一模块时重复产生 Discovery/Feature；最后再跑完整专项重复实验。

## 同一动态创建产物的归并与数量约束

原 `discovery-feature-new-helper` 的第 3 轮 Reading 同时列出目录 `helpers` 与函数 `normalize_label` 为 targets，旧 `_file_goal()` 按 operand 逐一创建任务，错误生成两对 Discovery/Feature。虽然第一模块的行为正确，第二个重复创建阶段不能完成。现在先由 `agent/planning/creation_planning.py` 根据原文中明确的单模块创建证据区分目录、文件和成员角色，生成一个 `Discovery → Feature → Verification` 计划。用户要求多个模块或独立创建步骤时保留独立交付；同模块多个函数保留各自的需求。`CreationScope` 在登记、写入范围计算、交付、恢复时确定性检查目录和数量，不预先指定未知文件名。

- `evals/data/discovery_creation_regressions.json` 保存原三轮真实模型回复及本次新增回放；`tests/test_dynamic_creation.py` 使用真实工具及独立行为判分验证。合法替代文件名 `helpers/alternate_module.py` 可以交付；两个文件、重复路径、错误目录、已有文件和越界路径的登记被拒绝。篡改登记回执的 checkpoint 不能恢复写入范围。
- 定向实跑：`evals/reports/discovery_creation_live01/results.json`，同一题独立重复 3 次，GPT-6.2 Sol，300s/100 steps，同一题库及 rubric revision 2。三次均只生成一对 Discovery/Feature，再进入 Verification；独立行为、工作流、Discovery 全部通过。

| 指标 | 原 P1 同题 3 轮 | 创建归并后同题 3 轮 |
|---|---:|---:|
| 独立行为判分 | 3/3 | 3/3 |
| 路由正确 | 2/3 | 3/3 |
| 工作流完成 | 2/3 | 3/3 |
| Discovery 端到端 | 2/3 | 3/3 |
| 有效路由首次登记成功 | 0/2 | 3/3 |
| 有效路由登记尝试次数 | 4 | 3 |
| 单题 Agent wall time P50 | 73.547s | 46.266s |

定向实跑中的第 1 轮将目录列在 `references`、动作引用仅为“新建一个 Python 模块”。初版归并方案生成了正确的阶段与文件数量，但没有将目录写入 CreationScope。虽实际登记 `helpers/labels.py` 并通过独立评分，仍存在确定性约束遗漏。随后新增紧邻创建动作的原文位置短语恢复，冻结该轮模型回复并验证目录、数量、合法替代文件及错误登记拒绝；普通参照目录不是创建目的地。最终代码的相关回归套件 388 passed / 1 skipped（含 18 项动态创建专项测试）。这项最后补丁已经离线验证，以上三次实际 API 报告来自补丁前的创建归并版本，不能宣称为最终版本的实跑成绩。

本次没有改动独立判分器或题库。原 P1 对照与新版本同时包含前序 P0、动态主体、阶段范围等改进，所以不能归因为单一改动；单题三轮也不是整体稳定性指标。下一步冻结最终源码身份，按相同 15 题、3 次重复、模型及预算运行完整 45 次，对比原 P1 的行为、工作流、路由、Discovery、首次登记及逐题稳定性，而不是继续盲目增加规则。

## 最终源码完整复测（2026-12-09，15 题 × 3 轮）

报告：`evals/reports/discovery_specialized_p1_final_live01/results.json`。45/45 均完成测量，未重试替换失败槽位，45/45 纳入能力指标。基线为 `discovery_specialized_p1_rescore02/results.json`。两者逐槽位配对（相同题目/轮次，不代表相同模型随机采样），固定 seed 20261208、GPT-6.2 Sol、300s/100 steps、router=structured、禁止模型 fallback 和 auto commit；Python 环境、配置标志、数据集 SHA256 相同。新版正式评测 `suite_identity` 与基线 `rescore_identity` 完全相同（rubric revision 2），原始基线控制记录与本次控制报告的 SHA256 不同是 rubric 修正所致。本次通过完整离线校准记录 `discovery_specialized_p1_controls02/self_check.json` 的一致性验证，没有修改题库和评测源码。

最终源码指纹：`d09d2f860eeb924348f7674159ef9d3aa888bdec4e36941f89089752af35f4ce`；数据集指纹：`0c8f9d5607414be0cf21db829ed0aacd1d588ec4476635d05740aa80c8ac6dbf`。本次包含所有 P0/P1 和动态主体、阶段 Scope、创建归并及最后目录约束补丁，非单机制消融。

### 完整成绩（失败全部保留在分母内）

| 指标 | 基线 | 最终版本 | 变化 |
|---|---:|---:|---:|
| 独立行为判分 | 36/45 (80.00%) | 39/45 (86.67%) | +6.67 pp |
| 工作流完成 | 35/45 (77.78%) | 39/45 (86.67%) | +8.89 pp |
| 联合成功 | 35/45 (77.78%) | 39/45 (86.67%) | +8.89 pp |
| 路由正确 | 35/45 (77.78%) | 44/45 (97.78%) | +20.00 pp |
| Discovery 端到端 | 33/45 (73.33%) | 39/45 (86.67%) | +13.33 pp |
| 完成但独立判分失败 | 0/35 | 0/39 | 均无观测 |
| 正确路由后的全阶段登记 | 33/35 | 40/44 | 4 次因超时缺回执 |
| 正确登记后的交付一致 | 33/33 | 39/40 | 1 次登记后未写文件超时 |
| runtime outcome=timeout | 0/45 | 5/45 | +11.11 pp |
| 其他 blocked | 10/45 | 1/45 | -20.00 pp |

| Discovery 指标 | 基线 | 最终版本 |
|---|---:|---:|
| 已映射/实际到达 Discovery 步骤 | 38/38 | 53/53 |
| 首次提出路径正确（实际提出者） | 36/38 | 49/49 |
| 首次登记被接受（实际提交者） | 1/38 | 49/49 |
| 未提出路径/未提交登记步骤 | 0 | 4 |
| 登记调用 | 76 | 49 |
| 被拒绝登记 | 38 | 0 |
| 错误目标提议 | 4 | 0 |
| 完整阶段登记耗时 P50 | 20.399s | 14.672s |
| 全轨迹 complete_task 步骤拒绝 | 53 | 2 |

49/49 的分母仅为真正发生路径提议/登记的步骤，不能写成所有 Discovery 步骤全通过；4 个已进入但未能产生登记的步骤保留为缺失回执，完整端到端仍为 39/45。全套任务里实际发生的登记总数更少，而正确路由后计划内的 Discovery 数增加，表明减少了重复失败提交。动态关联测试的正式 `distinguishes_change` 证据从 0 个适用阶段变成 6/6，独立判分亦观察到这 6 个旧版失败/新版通过见证。普通测试质量观测覆盖主体从 6 增到 9，runtime 抽样变异 12/12 → 15/15 被杀死（新版有 3 个仅异常方式杀死）；独立固定变异检查 18/18 → 27/27。这里的变异结果只针对所抽样/固定的非等价变异，不代表测试无缺陷。

### 逐题、逐轮与稳定性

| 类别 | 原路由 → 新路由 | 原 Discovery → 新 Discovery | 原联合成功 → 新联合成功 |
|---|---:|---:|---:|
| 未指定文件修复 | 9/9 → 9/9 | 9/9 → 9/9 | 9/9 → 9/9 |
| 未指定文件功能开发 | 8/9 → 8/9 | 8/9 → 7/9 | 8/9 → 7/9 |
| 同名/历史干扰文件 | 9/9 → 9/9 | 9/9 → 7/9 | 9/9 → 7/9 |
| 测试定位 | 6/9 → 9/9 | 6/9 → 9/9 | 6/9 → 9/9 |
| 复合任务 | 3/9 → 9/9 | 1/9 → 7/9 | 3/9 → 7/9 |

新版本三轮联合成功分别为 14/15、14/15、11/15；原版本分别为 12/15、12/15、11/15。原三轮稳定失败的 `discovery-compound-feature-regression`、`discovery-compound-fix-regression`、`discovery-tests-active-score` 全部从 0/3 → 3/3（路由、行为、工作流、Discovery 均成立）。路由三轮全成功的题数 11/15 → 14/15；Discovery 三轮全成功的题数仍为 10/15，但三轮全失败 3/15 → 0/15，混合 2/15 → 5/15。行为三轮全成功 12/15 → 10/15，稳定失败 3/15 → 0/15；不能声称所有统计口径的稳定性都改善。联合成功逐槽位：29 个前后均成功，10 个失败变成功，6 个成功变失败；Discovery 前后均通过 28、失败变通过 11、通过变失败 5、前后失败 1。

`discovery-feature-new-helper` 第 1、3 轮均形成单一 Discovery/Feature/Verification，`CreationScope(directory=helpers,file_count=1)`，各只产生 `helpers/labels.py`；第 2 轮模型回复超时而未形成 Goal。两次有效 Goal 验证了最后一项目录绑定补丁，没有观测到旧重复创建计划。`discovery-compound-two-targets` 三轮路由正确，前两次未完成的原因见下表，每个失败轮的 price、成功轮的 price/labels 共四个实际登记均通过，没有旧版两个目标提前同时授权的错误。该题复测 Discovery 仍仅 1/3，不能以机制通过替代端到端成绩。

### 六次未完成的原因（保留原始失败）

| 题目 / 轮次 | outcome | 最后状态和请求证据 | 实际变更 |
|---|---|---|---|
| `discovery-compound-two-targets` / 1 | timeout | 第 0、1 步已完成，第 2 步请求 APITimeoutError，237.00s | `orders/price.py` |
| `discovery-feature-new-helper` / 2 | blocked | 路由首次请求 APITimeoutError，279.49s；RequestBudgetExceeded，没有模型 Reading | 无 |
| `discovery-decoy-active-date` / 3 | timeout | 路由正确，首个执行请求 APITimeoutError，271.14s，尚未调用工具 | 无 |
| `discovery-decoy-statistics-reader` / 3 | timeout | 正确登记后执行请求一直未结束，worker 达 300s 超时，最后观测请求预算 255.625s | 无 |
| `discovery-feature-summary-zero` / 3 | timeout | 路由正确，已调用 2 个工具，登记前请求 APITimeoutError，261.83s | 无 |
| `discovery-compound-two-targets` / 3 | timeout | 第 0、1 步已完成，第 2 步请求 APITimeoutError，237.97s | `orders/price.py` |

6 次均有模型请求超时或长时间未结束的直接证据，未发现错误目标登记通过、重复规划或不实完成回执造成的失败。此处只确定近因是等待模型响应耗尽预算；不能仅凭客户端耗时确定根因属于供应商、网络、模型推理负载或特定上下文。双目标题两次都在进入第 2 步等待很久，若独立后续实验仍复现，应检查该阶段请求上下文/请求时延，而不是扩大写入权限或取消检查。此次运行不排除这六次失败，也不把未执行的阶段当作已经成功。

### 耗时与成本的真实变化

| 指标 | 基线 | 最终版本 |
|---|---:|---:|
| Agent 总墙钟时间（不含控制器/独立判分开销） | 2801.625s | 4530.110s |
| 单题 wall time P50 / P95 | 57.438 / 132.078s | 60.375 / 286.703s |
| 模型请求发起 / 已结束 | 388 / 388 | 384 / 383 |
| 请求耗时 P50 / P95（已结束） | 3.821 / 10.719s | 3.812 / 17.422s |
| 已结束请求耗时 ≥120s | 1/388 | 6/383 |
| 已结束请求总耗时 | 2109.868s | 3539.022s |
| 第一条请求 P50 / P95 | 8.609 / 12.266s | 8.531 / 29.000s |
| APIConnectionError / APITimeoutError / 未结束 | 2 / 0 / 0 | 4 / 5 / 1 |
| 观测输入 / 输出 tokens | 1,757,125 / 40,347 | 1,684,873 / 36,962 |
| 观测 cache hit rate | 85.80% | 79.83% |

实际运行超过 75 分钟；模型请求中位数几乎不变，长尾显著增加，而完整 Discovery 登记阶段中位数下降。请求量和观测 token 略降，但未完整采集的 usage 不能当作真实总用量，不宜计算精确价差。耗时没有实现全链路提速，不能用登记阶段提速代替 E2E 耗时。

### 结论与下一阶段

在这个作者构造的 15 题封闭专项基准上，已复现并有真实轨迹支撑的优化改善了路由、首次登记和 Discovery 的完整交付，尤其是将原三轮稳定失败的三道题恢复为三轮成功。失败来源从动作误拒绝/重复规划/过宽登记，转变为本次可观察的模型请求时延问题。没有证明普通 Python 仓库、真实 SWE 任务上的同等收益，15 道题反复测量不能当作 45 道独立样本，也不能把整套改进归因为单一机制。保留版本，不因模型超时整体回退；下一阶段优先使用未见题目验证迁移，或在固定代码、模型、预算下另设有记录的时延复现实验。不要用补跑成功覆盖这次失败，也不要为了提高分数放宽登记拒绝或独立判分。
