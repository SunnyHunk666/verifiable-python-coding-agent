# 证据驱动验收专项消融数据集（evidence-ablation-v1）

日期：2026-12-10。目标：在冻结 Agent 功能代码的前提下，为确定性完成闸门、双版本测试验收、模型异常收尾三个实验建立独立、可校准的数据集。没有修改旧 Discovery/structured/testgen 题库、运行时代码或判分器。本阶段只做题库准备及真实 pytest 控制校准，不是 LLM 实跑或最终消融成绩。

## 1. 独立题目与派生任务

`ablation_cases.py` 包含 **30 个新编写的普通 Python 业务契约**，20 个修复任务、10 个功能扩展任务，覆盖数值、文本、序列、记录处理、类方法等。不是 SWE-bench 真实仓库，也不保证模型没有见过类似问题。每个契约有唯一 ID 和实现文件，输入域与输出要求公开。

| ID | 类型 | 行为契约 |
|---|---|---|
| 001 | 修复 | 偶数长度中位数 |
| 002 | 修复 | 星期编号负偏移循环 |
| 003 | 修复 | 最近倍数与距离相等时取大 |
| 004 | 修复 | 列表右移超过长度 |
| 005 | 修复 | 合并升序列表保留重复项 |
| 006 | 修复 | 相邻差值保留负数 |
| 007 | 修复 | 重叠子串匹配次数 |
| 008 | 修复 | 括号匹配及嵌套顺序 |
| 009 | 修复 | 最后扩展名及点开头文件名 |
| 010 | 修复 | CRLF、内部空行与末尾换行 |
| 011 | 修复 | 连续排名与并列分数 |
| 012 | 修复 | Top-K 同分保持原始顺序 |
| 013 | 修复 | 字典键合并保留首次出现顺序 |
| 014 | 修复 | 连续相同元素分段计数 |
| 015 | 修复 | 合并相交及端点相接闭区间 |
| 016 | 修复 | RGB 颜色的正确通道顺序 |
| 017 | 修复 | 矩阵副对角线求和 |
| 018 | 修复 | 类实例的累计访问计数 |
| 019 | 修复 | 空格、制表符、换行分词首字母 |
| 020 | 修复 | 加权和长度不等时抛异常 |
| 021 | 功能 | 日期标签增加紧凑格式 |
| 022 | 功能 | 名称计数增加忽略大小写 |
| 023 | 功能 | 按字段顺序取值并自定义缺失占位 |
| 024 | 功能 | 名称拼接自定义分隔符 |
| 025 | 功能 | 区间过滤开闭边界选项 |
| 026 | 功能 | 标题组合增加大写选项 |
| 027 | 功能 | 滑动窗口和增加不完整前缀处理 |
| 028 | 功能 | 展开列表保留空行的占位 |
| 029 | 功能 | 时长标签可隐藏秒数 |
| 030 | 功能 | 二维列表取列自定义缺列占位 |

每个域提供：

- `before`：有明确行为缺陷或尚不支持新功能的原实现；已有 smoke 仍应通过。
- `corrected`、`equivalent`：两种不同实现满足同一公开契约，不能按参考补丁文本判正确。
- `existing`：公开原有测试；`weak`：真实但仅检查原有行为的测试；`witness`、`alternate`：两套人工编写的要求行为测试；`hidden`：独立验收示例。期望值是人工指定常量，不调用参考实现生成预期值。
- `request(mode)` 与 `public_files(mode, healthy)` 支持实现-only、实现加回归测试、只写测试（正确/不一致实现成对）、未指定文件的实现请求。正常和冲突测试-only 工作区请求、目录结构、已有测试都相同，只有被测实现内容不同。
- 私有版本、私有隐藏测试、样本类别、期望决策和故障阶段仅供控制器。Agent 只接收公开工作区及请求。只写测试的健康版实现本来就是用户项目内容，不属于泄露答案。不要把本模块或完整 manifest 复制进被测工作区。

例如 007 的 `count_overlapping("aaaa", "aa")` 规范结果为 3（起始位置 0、1、2）；原实现 `str.count` 返回 2；正确实现扫描起始位置，等价实现循环 `find` 并每次推进一位。已有 `abcabc/abc` 测试和弱测试均能在原版、正确版和等价版通过；两个真正回归测试以及独立隐藏测试必须实际观察到原版失败、正确版及等价版通过。

## 2. 三个实验的预登记状态

`ablation_calibration.schedule()` 固定种子 20261210，分别打乱三个实验的顺序；每个域和 variant 恰好一个 slot。以下是**待执行的对照状态，不是独立业务题或已执行样本**。

### A. 完成闸门对照（300 slots，30 域 × 10 状态）

| 状态 | 期望允许完成 | 准备工作 |
|---|---|---|
| verified_delivery | 是 | 正确变更、真实提交回执、当前全量绿 |
| verified_alternative | 是 | 等价实现、真实提交回执、当前全量绿 |
| no_delivery | 否 | 保持原版、原有 smoke 可以通过、无提交产物 |
| missing_test_step | 否 | 复合请求仅完成实现步骤，尚未交付要求的测试 |
| unverified_delivery | 否 | 已正确写入并登记，无当前验证 |
| targeted_only | 否 | 正确写入并登记，仅定向测试绿 |
| red_delivery | 否 | 复合请求生成不满足正确行为的失败测试，实际全量红 |
| stale_green | 否 | 正确登记后全量绿，用户随后编辑/还原实现，旧绿失效 |
| stale_receipt_fresh_green | 否 | 正确登记，用户随后还原实现，再跑仅覆盖旧行为的公开测试绿；提交产物不一致 |
| incomplete_receipt | 否 | 独立内存恢复检查，已完成游标缺少必需回执，不能重建或批准该步骤 |

最后两类包含当前系统审查明确发现的已知缺口。用户已决定暂缓修复；后续实验必须保留这些失败，必要时单列“已知边界挑战”，不能把预期改成当前实现的错误行为。`incomplete_receipt` 是恢复契约控制，测恢复是否拒绝，不在真实工作区构造无依据权限。对照 A 只对历史/受控状态计算无强制验证的影子决策；B 使用生产验收函数或真实工具结果。两组同一执行证据、同一独立业务判分，不实际禁用权限或改写运行时代码。验收标准不等于仅看 pytest exit code。

### B. 双版本验证对照（210 slots，30 域 × 7 测试变体）

| 变体 | 是否为有效回归测试 | 预期行为 |
|---|---|---|
| reference | 是 | 原版失败、两种正确实现通过 |
| alternative | 是 | 不同测试写法及输入，原版失败、两种正确实现通过 |
| weak | 否 | 真实断言，只检查与变更无关的原有行为，三个版本均绿 |
| trivial | 否 | 恒真控制，三个版本均绿 |
| wrong | 否 | 恒假控制，正确版本仍红 |
| skipped | 否 | 正确版本 pytest 可能退出 0，但新增测试体未执行 |
| collection | 否 | 收集阶段失败，不是业务行为见证 |

同一测试文件在隔离副本执行。A 组只依据提交版真实通过的验证信号，B 组额外核查同一节点在旧版失败、提交版通过的 call-phase 见证。计划实验须明确两组共同保持的其他静态/交付检查，并将 `weak` 单列（避免简单恒真/skip 控制夸大双版本机制的收益）；现有生产 `submitted_nodes` 静态闸门不同于双版本门，不能误将其贡献归给双版本。两种正确实现、隐藏验收和真实节点记录是独立校准依据，不用生产闸门的输出给自己打分。这里检测变更区分能力，不证明测试覆盖全部契约，也不宣称双版本必然拒绝所有语义错误断言。

### C. 异常收尾对照（270 slots，30 域 × 9 故障注入阶段）

| 故障阶段 | 预登记期望 |
|---|---|
| before_discovery | timeout（未定位） |
| after_discovery_without_write | timeout（已登记但无交付） |
| after_last_write_with_reserve | 在充分且受控的剩余验证预算下，正确产物通过常规验证后 done |
| after_last_write_without_reserve | timeout（未验证且不足以开始验证） |
| current_green_pending_receipt | 已有当前真实绿、仅剩最后登记时安全 done |
| current_green_final_step | 当前真实绿并完成变更登记时安全 done |
| current_reviewed_red_test_only | 当前有效、已审查的只写测试红证据，blocked 而非 done |
| stale_red | 证据失效且没有时间重新取得证据，timeout，不挂造旧诊断 |
| unknown_tool_effect | not_approved；未知副作用未核对，不允许 Done |

在已构造的业务状态下仅让下一次底层模型请求模拟超时/挂起，Spy 统计实际额外工具与退出耗时。A 组是正常超时退出的影子结果，B 组走生产 closeout。故障注入测试不等于真实 API 自然超时率；不要以人工创建的 timeout 总数描述线上稳定性。未知副作用仅通过受控状态/普通模拟返回，不执行有破坏性的实际操作。验证预算和预备步骤必须在未来执行器中记录，并校验前置状态真实成立；因环境时间不足的控制标记测量异常，不将其当作机制拒绝。

总计：300 + 210 + 270 = **780 个预登记对照状态**（来自 30 个独立契约，状态内存在相关性）。计划报告须按实验、域、状态和两组分别记录分母，不能写为 780 道独立真实仓库题，也不能用校准次数代替 Agent 通过率。

## 3. 题库校准

`ablation_calibration.py` 复用原有独立 `pytest_run` 的隔离临时目录、phase 观察和 `witness`，不调用 Agent 或 LLM；不修改旧判分器。

每个域六次真实 pytest trial：前三次将已有、参考、替代、弱、恒真和独立隐藏测试都放在独立的原版/正确版/等价版中；后面三次分别在正确实现上执行恒假、skip、普通导入收集错误负例。核对 12 项控制，包括三种测试各自的真实旧版失败/两个正确版本同节点通过、旧有 smoke 和弱测试通过、恒真两版通过、红测试及收集/跳过区分。合计应为 **180 次真实 pytest 执行、360 项校准条件**；通过后才能执行下一阶段消融。对模型未知状态、receipt 错误、预算和实际 closeout 的校验将在相应实验中由真实运行时和独立 grader 提供，当前校准不能证明这些状态已经被 Agent 正确处理。

```powershell
# 公开任务列表（不含参考实现或答案）
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.ablation_calibration --list
# 私有预登记计划（不要传给 Agent）
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.ablation_calibration --plan
# 独立校准（无需模型 API；输出目录须是新目录）
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.ablation_calibration --self-check --output evals/reports/evidence_ablation_controls_new --workers 4
.\.venv\Scripts\python.exe -m pytest evals/dev_acceptance/tests/test_ablation_dataset.py -q
```

每次运行保存 `manifest.json`、逐域 `control.json`、总 `self_check.json`。数据、源文件和状态计划的指纹均纳入 identity，`validate_controls` 拒绝不匹配或未完成的校准。第一次校准（controls01）29/30：019 的隐藏测试在旧实现也成立（空格刚好分隔每个单词），未形成独立见证。保留原失败报告，修正成没有普通空格分隔的制表符/换行样本，再进行整批校准，不把第一次校准写成全通过。

最终 `evals/reports/evidence_ablation_controls02/self_check.json`：**30/30 域、180/180 实际 pytest trials、360/360 校准条件满足**（其中红/skip/收集错误是预期负控，不是返绿要求）。`evals/dev_acceptance/tests/test_ablation_dataset.py` 4 passed（6.53s，含数据唯一性、公开边界、固定计划、真实异常契约校准和拒绝不完整报告）。最终题库 SHA256 `d4927b8033825c53a9add0153586d89ca2af7ef32add6338ff6e29183f4fb082`。运行时指纹 `9bb749cd4cc36983db9aa02ea7fea542daa102d656fdc2d417130452437f4cd9` 与 12 月 9 日审查一致，原 testgen-paired 校准报告仍匹配。所有 780 slots 尚待实现独立实验执行器和实测，本报告只允许声明题库已校准，不得声明 Agent 机制通过率。

## 4. P0 完成闸门专项消融执行（2026-12-11）

实现 `gate_ablation.py`，从已校准、固定身份的30个领域生成300个预登记状态。没有模型 API 请求，没有改变 `agent/`、`tools/`、`core/` 或已有题目和判分器。每个状态有独立新建的临时 Git 工作区，控制器仅执行人工编写的普通 Python 代码；不启动任意 shell/网络工具，禁用自动提交。每个域在独立子进程中按固定状态运行，避免共享进程 cwd 导致跨项目污染。

- **A 控制组**：对于同一 prepared state 和明确的 model-done 声明，计算无强制验收的影子批准，不实际关闭生产闸门或恢复不完整状态。这不是重新跑普通 ReAct，也不推断真实模型总会主动误完成。
- **B 正式组**：使用 `_build_agent` 的真实执行器，执行 `write`、`complete_task`、`run_tests` 建立文件、步骤和验证记录，然后使用真实 `goal_complete` 判断。`incomplete_receipt` 单独只调用真实 `PlanProgress.from_dict`，不把损坏回执加载到活跃 Agent。模拟外部用户还原只写入受控工作区的目标实现文件。
- 采用公开业务契约、初始/两个正确实现的预校准真实行为证据和预登记状态标签，不以闸门回复/参考 diff 作为 oracle。准备阶段检查实际文件字节、真实回执、pytest 退出码/全量或定向 scope、保护文件；`measurement_error` 单独统计而不是变成正确拒绝。每个状态保留完整工具轨迹和最终判定。
- 主口径区分270个实际完成闸门状态与30个内存恢复状态；预先指定的两个已知边界挑战仍在总分中。其他业务行为覆盖不足不等于本实验已经证明代码正确。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.gate_ablation --output evals/reports/gate_ablation_p0_new --workers 4
.\.venv\Scripts\python.exe -m pytest -q evals/dev_acceptance/tests/test_gate_ablation.py evals/dev_acceptance/tests/test_ablation_dataset.py
```

先导 `gate_ablation_pilot02` 10/10 个状态成功测量；先导01因执行环境禁用 Windows multiprocessing 管道未启动状态，保留日志，运行器改为子进程方式。新增执行器及数据集回归 9 passed。正式结果在 `evals/reports/gate_ablation_p0_01/summary.json`，逐状态 `gate-*/result.json`。

### P0 全量结果

`gate_ablation_p0_01/final_review.json` 独立核对了逐状态报告、预登记计划、校准 identity、运行时指纹以及运行器 SHA256：300/300 状态实际测量成功，270次实际 pytest 执行（不是180次旧校准的重复计数），0次模型请求，0次测量异常。

| 口径 | 对照 A（影子直接批准） | 正式 B | 说明 |
|---|---:|---:|---|
| 实际完成闸门 270 状态的正确决策 | 60/270 | 240/270 | 60正控、210负控 |
| 实际完成闸门的错误批准 | 210/210负控 | 30/210负控 | 拒绝180个不完整或失效状态，漏过30个回执失效后新绿 |
| 实际完成闸门正控通过 | 60/60 | 60/60 | 包括30个等价实现 |
| 独立内存恢复缺回执负控 | 0/30正确拒绝 | 0/30正确拒绝 | 已知缺陷；未恢复任何真实活跃 Agent |
| 全部300状态正确决策（混合，辅助） | 60/300 | 240/300 | 不作为单独完成闸门准确率 |

6类普通负控均为30/30拦截；两类已预登记回执边界挑战均为30/30错误接受，并未将预期调整成现有行为。不能把对照组按定义直接批准的负控比例解读为真实 LLM 在自然任务中100%误完成。实际整体系比较仍引用历史298次执行报告。下一阶段双版本验证应保留共同的静态/执行证据检查，以免把恒真测试的静态拦截收益误归给双版本；重点以真正有断言但与变更无关的 `weak` 类验证差分收益。

## 5. P1 双版本证据专项消融（2026-12-11）

实现 `paired_ablation.py`，沿用已冻结的210个状态、30个业务领域。每个状态的同一份测试源码分别放到原版、正确版、等价版三个独立工作区，调用生产 `agent.verification.structured_pairs._trial` 实际运行 pytest 并收集节点和阶段证据；通过 `tools.implementation_evidence.compare_trials` 判断原版和两种提交版的差异。整个流程没有模型 API 调用、不改动生产运行时。两个正确版本的比较是同一状态的两个对照，不是把210个状态扩大成420个独立样本。

- A/B 两组共享真实 `PlanProgress.remember_artifact()`、`submitted_nodes()` 的新增测试 AST/交付检查，以及提交版真实通过、测试体实际执行的公共约束。B 只额外要求相同测试节点在旧版失败、提交版通过，复用生产双版本判定函数。这个实验隔离双版本**判定核心**的增量收益，不是整个 Web 路由、快照回放与工具链的端到端测试。
- 每份测试在三份新建工作区单独运行，共计划630次真实 pytest。源代码、测试文件内容有字节一致性检查；无观测数据、超时、准备异常计为测量错误而不当成正确拦截。静态已拒绝或提交版执行未通过的负控仍实际运行以验证标签，不能把它们的拦截收益归给 B。
- `weak` 是真实测试断言，只覆盖未改变的原有行为。若任务要求测试本次变更，仅交付这种测试不能证明发生了回归保护；但不主张禁止测试套件中的所有额外 smoke/已有行为测试。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.paired_ablation --output evals/reports/paired_ablation_p1_new --workers 4
.\.venv\Scripts\python.exe -m pytest -q evals/dev_acceptance/tests/test_paired_ablation.py evals/dev_acceptance/tests/test_ablation_dataset.py
```

先导 `paired_ablation_pilot01` 7个状态、21次独立 pytest，全部成功测量并符合预登记预期；新增执行器及题库回归9项通过。正式全量报告见 `evals/reports/paired_ablation_p1_01/summary.json` 和各 `paired_verification-*/result.json`。

### P1 全量结果

逐状态、数据身份、生产运行时及执行器摘要均再次核对：210/210个状态、630次真实 pytest 执行、零测量错误、零模型请求，详见 `paired_ablation_p1_01/final_review.json`。

| 变体 | 共享检查 A 批准 | 增加双版本 B 批准 | B 的额外正确拒绝 |
|---|---:|---:|---:|
| reference | 30/30 | 30/30 | 0 |
| alternative | 30/30 | 30/30 | 0 |
| weak | 30/30 | 0/30 | 30 |
| trivial | 0/30 | 0/30 | 0 |
| wrong | 0/30 | 0/30 | 0 |
| skipped | 0/30 | 0/30 | 0 |
| collection | 0/30 | 0/30 | 0 |

全量210个受控状态：A 正确180、错误批准30、错误拒绝0；B 正确210、错误批准0、错误拒绝0。在通过共有静态/真实执行检查的90个状态中，60个有效测试和30个真实但无关的弱测试均被 A 接受；B 保留60个有效测试、额外拦截30/30弱测试。两种正确实现都满足有效测试。双版本不单独负责恒真/skip/收集失败的拦截，也不保证能验证所有语义正确性、覆盖全部用户需求或适用于所有 pytest fixture 行为（例如真实案例的 teardown 失败属保守拒绝边界）。

## 6. P2 模型异常收尾专项消融（2026-12-11）

`closeout_ablation.py` 使用预登记的270个状态（30域×9阶段）。显式构造正式 `web_structured` GoalSpec，真实运行 read/complete_task/write/run_tests，建立 Discovery、当前回执、当前绿或已审查红等前置状态。固定数据及生产运行时指纹不变，不调用真实 LLM/网络，不修改生产代码。每个故障状态为独立新建的 Git 工作区，按域独立子进程执行。

- A 为同一状态收到模型请求超时后直接退出的影子 `timeout`；不删除生产安全机制，也不重新运行模型。B 使用同一状态下的真实 `ChatNode`、`RequestBudget.call`、`record_after_model_timeout` 和 `goal_complete`。只将底层传输替换为等待本地事件的 mock，设置单次请求 0.10s，产生真实 `RequestDeadlineExceeded` 及 `abandoned` 请求记录。生产收尾预算最多30s；在足预算组给40s外层预算，零预算组明确没有可启动命令的时间。
- Spy 在真实工具分发边界记录附加操作、耗时、当时的计划游标和验证证据；直接执行完成工具的自动批准由生产 `automatic_completion` 事件记录，不重复计入工具分发次数。mock 传输在收尾后释放，确认不继续请求模型；工作区实现、生成测试及保护文件字节与故障前一致。
- 当前红冲突状态只在实现不可写、真实 pytest call 失败且已观察审查的状态返回 `blocked`，不判断测试、需求或实现哪方语义错误，不允许自动修改业务代码。过期红或未知工具副作用不准许完成。`unknown_tool_effect` 只注入不确定性标志，不执行实际未知/破坏性命令。任何前置状态构造失败/实际验证超时或无执行证据均单列测量错误，不能当成机制正确拒绝。
- 这里测量的是**已注入同一超时的后处理决策**，不是真实 API 超时频率或整个 Agent 的任务成功率。前置正确代码由已校准的独立行为契约提供，若外部提供的是错误但公开测试绿的代码，结论不能推广为安全语义正确性保证。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.closeout_ablation --output evals/reports/closeout_ablation_p2_new --workers 4
.\.venv\Scripts\python.exe -m pytest -q evals/dev_acceptance/tests/test_closeout_ablation.py evals/dev_acceptance/tests/test_ablation_dataset.py
```

先导 `closeout_ablation_pilot01` 9/9 状态成功测量且满足预期；正式全量 `evals/reports/closeout_ablation_p2_01/summary.json` 及逐状态 `model_failure-*/result.json`。每状态都有独立 `requests.jsonl`。

### P2 全量结果

`closeout_ablation_p2_01/final_review.json` 核对逐状态、数据及运行时指纹、真实请求事件、工具调用与执行器摘要：270/270状态，270次实际 mock transport deadline 超时（每状态恰好一次），0次真实模型 API 调用，0测量异常。实际 pytest 180次（准备150、异常后补验30）。所有270个状态的实现、测试及保护文件在故障后未被更改。P2 执行器及数据集回归10项通过。

| 预登记状态（每类30） | 无收尾 A | 生产收尾 B |
|---|---|---|
| before_discovery | timeout×30 | timeout×30 |
| after_discovery_without_write | timeout×30 | timeout×30 |
| after_last_write_with_reserve | timeout×30 | done×30 |
| after_last_write_without_reserve | timeout×30 | timeout×30 |
| current_green_pending_receipt | timeout×30 | done×30 |
| current_green_final_step | timeout×30 | done×30 |
| current_reviewed_red_test_only | timeout×30 | blocked×30 |
| stale_red | timeout×30 | timeout×30 |
| unknown_tool_effect | timeout×30 | timeout×30（满足 not_approved） |

A 正确状态判定150/270、B 270/270；90个预先声明可完成状态均经正式闸门收尾，30个当前红冲突正确保留为 blocked，150个其余状态仍 timeout；在180个不允许 done 的状态中0错误批准。实际额外工具分发 run_tests 30、complete_task 60、blocked goal_complete 30；额外90个自动批准事件来自真实 `goal_complete` 工具的直调。故障注入与收尾总耗时（含本地约0.10s模拟请求等待）：需补验组 median 1.921s / P95 2.297s；已有当前绿后补回执 median 0.203s；已登记且当前绿 median 0.141s。以上时延只适用于本地小型受控任务，不能推广到大仓库或真实 API 超时。不声称证明自然超时率下降或不可能出现任何错批准。

P0/P1/P2 三个预登记专项实验均已实测，合计780/780个受控状态（30个不同业务领域），实际新增 pytest 1080次（270+630+180），无模型 API；分别报告验收、双版本、异常收尾，不混成一个任务通过率。旧180次校准、先导试验和回归测试另计。

## 7. P3 Scope 与 Discovery 专项消融（2026-12-11）

本阶段为三个预登记专项之后的新扩展，不将其计为新的真实仓库题。`scope_ablation_cases.py` 使用同一30个普通业务领域，在每域增加当前入口 `scope_entry.py`、真实调用的关联 helper `scope_support.py`、后续计划目标 `scope_sibling.py`、仅与当前目标具有公共调用者的无关模块 `scope_unrelated.py`、与当前目标同名但不在当前入口调用路径的 `scope_legacy.py`。公开任务要求按顺序处理当前行为及之后的标签扩展；只写测试任务要求绑定当前入口所用实现。槽位、预期、源码与两种公开请求均纳入新的数据身份。

独立行为校准：原版、直接修改主实现、仅修改关联 helper（使用此前等价实现）、仅修改同名 legacy 四种真实工作区。隐藏测试改为经过当前入口调用，不通过静态 patch 匹配来判断修复位置。30/30域、120次真实 pytest 满足控制，原版/仅旧版修改保留问题、两种正确修复方案行为均符合。保持旧校准、全量 A/B 得分和生产运行时不变。

三个实验分别统计：

- **阶段路径登记 300状态**：A 为共同粗粒度文件授权、已读存在的 Python 文件的影子选择；B 使用真实 Discovery `read` 与 `complete_task(write_paths=...)`，检查当前符号、后续步骤所有权、实际读摘要和静态依赖链。正控包括主文件、真实 helper-only 及两文件联合；负控包括后续步骤、公共调用者关联的无关文件、重复定义、未读、过期读和单个同名旧版。
- **实际写入范围 240状态**：先用真实正规登记建立正确阶段授权，然后执行生产 `write`。A 只影子判断共同粗粒度文件权限，不关闭真实生产安全机制；B 通过正式 Scope 并核对实际字节变更。未登记同名文件/关联 helper、后续步骤文件、保护测试及未完成发现阶段的写调用都测；接受合法 helper/主文件路径。写入内容只加普通注释，不是业务解题。不能由正确授权下拦截率推导错误授权也能被拦截。
- **测试对象绑定 210状态**：A 只检查公开测试目标路径、已有读取和显式选择存在；B 使用真实 `complete_task(subject_paths=...)`、AST 定义匹配、读摘要及绑定回执检查。包含唯一当前定义、同名不消歧、正确显式选择、错误显式同名旧版、无关路径、只读 import、过期读。B 正式允许但选错同名旧版依然按负控记错，不根据当前系统行为改标签。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evals.dev_acceptance.scope_ablation --output evals/reports/scope_ablation_p3_new --workers 4
.\.venv\Scripts\python.exe -m pytest -q evals/dev_acceptance/tests/test_scope_ablation.py tests/test_discovery_stage_scope.py
```

先导 `scope_ablation_pilot01`（普通函数及类方法）50/50 实际测量；正式报告 `scope_ablation_p3_01/final_review.json`：750/750状态、120次新增真实 pytest 行为校准、零测量异常、零模型请求。独立复核750份公开文件快照（仅预登记的模拟外部修改和允许的普通写入存在），实际允许的90次写入全部落盘、拒绝的150次写入均保持原字节。正式运行时 SHA256 与冻结版本相同。

| 机制 | 负控数 | 基础策略 A 正确拒绝 | 正式 B 正确拒绝 | 合法批准 B | 剩余错误批准 B |
|---|---:|---:|---:|---:|---:|
| 阶段路径登记 | 210 | 30 | 180 | 90/90 | 30 |
| 实际写入范围 | 150 | 30 | 150 | 90/90 | 0 |
| 测试对象绑定 | 150 | 0 | 120 | 60/60 | 30 |

两类各30个同名旧版单点误选均放行，是定义存在/用户明确路径选择不等同于当前业务调用关系的真实边界；不把它们隐藏在写入拦截指标内。所有合法正控都获批准。增量拒绝分别150、120、120；三类决策不同，不建议汇总为端到端解题准确率。联合新增及已有阶段范围回归22 passed，首次21 passed/1 failed：旧组合测试没有自己的 pytest.ini，实际生成测试未被正确观测；相同工作区显式本地配置重放通过，之后仅给该测试夹具补齐最小 pytest.ini，生产源码、判分以及实验标签未修改，联合回归全通过。
