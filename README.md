# 面向 Python 仓库的 Coding Agent

用自然语言修复 Bug、开发功能、编写回归测试。Agent 在本地仓库里查找文件、修改代码、运行测试。**模型提出完成请求，Python 执行器根据任务要求和验证记录决定能否交付。**

举个例子。你让 Agent 修复一个解析错误，测试通过后，它又改了一行代码。此时上一次测试结果已经过期。即使模型说“修好了”，系统也会要求它重新验证。

在 7 个开源仓库的 90 道任务上，纯 ReAct 首轮通过 **59/90**，完整架构通过 **64/90**。整体差异未达统计显著。测试生成多通过 4 道，功能开发少通过 1 道。[查看分项结果](#真实仓库对照实验) · [查看失败案例](#实验中发现了什么)

[快速开始](#快速开始) · [变异测试](#变异测试代码已经跑到了断言能发现错误吗) · [mini-SWE-agent 对照](#与-mini-swe-agent-的三组对照) · [判分器自检](#为什么什么都不改也能通过) · [空转与失败分类](#一道题超时了模型到底在做什么)

## 快速开始

需要 Python 3.12+ 和 Git。以下命令在仓库根目录运行，示例使用 Windows PowerShell。CLI 会在本地读写文件、执行项目测试，建议先用可信仓库的临时副本体验。

### 安装与配置

```powershell
uv sync --locked --extra web --group dev
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

没有 uv 时，可用 Python 自带的虚拟环境安装依赖：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install openai pyyaml fastmcp ddgs python-dotenv "prompt-toolkit>=3.0.50,<4" pytest pyarrow fastapi uvicorn httpx
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

在本地 `.env` 中填写 `OPENAI_OFFICIAL_API_KEY`，并在 [config.yaml](config.yaml) 中确认供应商和模型可用。使用其他供应商时，同步检查 `default`、`tiers` 与对应的 `api_key_env`。真实模型请求会消耗 API 额度。Linux 和 macOS 下将下文的 `.venv\Scripts\python.exe` 换成 `.venv/bin/python`。

### 用 CLI 执行任务

```powershell
.venv\Scripts\python.exe -m agent.create_agent
```

可以先试一条只读请求，再尝试修改代码：

```text
解释一下 agent/cli.py 里 _read_chat_input 如何处理多行粘贴。
```

```text
/goal 给 agent/cli.py 的 _read_chat_input 补一个回归测试：
用户先输入中文问题，再粘贴带空行的函数和调用语句。
检查整段内容只提交一次，并保留缩进。只改测试文件。
```

- **Enter 换行，先按 Esc 再按 Enter 发送**。可整段粘贴代码和报错。Ctrl+C 取消草稿，空输入时 Ctrl+D 退出。行模式下用单独一行 `/paste` 开始、`/end` 结束。
- 需要确认时，先检查计划和文件范围，再输入 `y` 并回车。高风险操作须输入 `yes`。用 `/goal status` 查看任务，`/goal clear` 清除目标，`quit` 退出。
- CLI 使用启动目录最近的 Git 仓库根作为工作区。只在可信项目中运行，文件写入限制无法隔离任意 Python 代码的副作用。

### 用 Web 查看意图和计划

```powershell
.venv\Scripts\python.exe -m web.server --port 8765
```

打开 [本地调试台](http://127.0.0.1:8765)，输入“给解析函数补个测试”，按 Ctrl+Enter 查看系统会追问什么、如何规划任务。Web 支持多轮澄清和反馈，执行任务请使用 CLI。

## 一次修复如何被验收

假设用户输入 **“解析器遇到空字符串会崩溃。请让它返回空列表，并补一个回归测试。”** 这条请求描述了期望行为，但没有指定文件。

| 阶段 | 模型负责什么 | 程序检查什么 |
| --- | --- | --- |
| 理解需求 | 复杂输入由模型提取动作、对象和原文依据，简单请求可直接走规则 | 校验原文引用，生成任务计划、读写范围和验收要求。关键信息不足时追问 |
| 定位文件 | 搜索入口、阅读实现和已有测试，提出要修改的路径 | 先只读探索，再核对读取记录、目标绑定和当前步骤的写入范围 |
| 修改与验证 | 修复解析器，编写测试，调用 `run_tests` | 登记变更文件和摘要。发生新的写入时使旧验证失效，按计划检查测试范围和结果 |
| 交付 | 调用 `goal_complete` 申请结束 | 核对步骤回执、当前工作区和验证结果。检查失败时返回具体原因，必要时重新打开相关步骤 |

### 怎样判断新测试真的测到了修复？

旧版解析器能处理普通数字，但对空字符串抛错。下面两条测试都可能在修复后通过：

```python
def test_normal_input():
    assert parse("1,2") == [1, 2]

def test_empty_input():
    assert parse("") == []
```

如果 Agent 只写了第一条，旧版也能通过，删除修复后测试仍然是绿的。第二条能把两个版本区分开。

对于具备修改前快照、且计划要求配对验证的任务，执行器在独立副本里运行同一批新测试，检查目标用例是否在旧版执行阶段失败、在提交版通过。收集失败、跳过测试都不能充当复现证据。仅给现有代码补测试时，系统没有天然的旧版故障可供对照，此时检查测试主体、断言和实际执行情况。

[双版本执行代码](agent/verification/structured_pairs.py) · [测试交付检查](agent/verification/test_delivery.py) · [完成条件](agent/verification/completion_gate.py)

### 变异测试：代码已经跑到了，断言能发现错误吗？

用户只说“给折扣函数补测试”时，手里只有一份现有实现。可以主动制造一个小错误，看看新测试能不能把它抓出来。下面是[项目里的真实用例](tests/test_test_quality.py)：

```python
def discount(price):
    if price >= 100:
        return price * 0.8
    return price
```

只写 `assert discount(200) == 160`，确实执行了折扣分支。如果把门槛从 `>= 100` 改成 `> 100`，200 元仍能打折，这条测试就漏掉了边界错误。

| 新测试的输入与期望 | 边界变异 `>=` → `>` | 算术变异 `*` → `+` | 检出数 |
| --- | --- | --- | ---: |
| 200 → 160 | 漏掉 | 发现 | 1/2 |
| 99 → 99、100 → 80、200 → 160 | 发现 | 发现 | 2/2 |

真正区分两个边界条件的是 **100 元**。这也解释了为什么我同时记录执行覆盖和变异结果：行覆盖告诉我测试跑到了哪里，变异测试告诉我改坏那一行后测试有没有反应。

系统根据结构化计划绑定的 Python 函数，用 AST 定位比较、算术、布尔表达式和部分常量。在临时副本上先运行本次新增或修改的 pytest 用例，确认原实现通过。再为每个变体创建独立副本，每次只改一个位置，重跑相同的测试节点。已有测试无法替新测试贡献分数。

- **计分**：变异分数 = 检出的变体数 /（检出数 + 存活数）。分别记录断言失败与运行异常。收集失败、fixture 出错和未执行的变体单列，没有有效变体时不打分。
- **运行时建议**：适用于已绑定被测对象、没有关联实现步骤且可在本地运行 pytest 的独立测试生成任务。默认每步最多 4 个变体，每任务最多 8 个，单次评估最多 25 秒。分数供复查使用，低分不会单独阻止交付。
- **离线独立判分**：自建开发验收集的测试生成题预置正确实现、等价实现和已知错误实现。新测试必须接受正确与等价实现，并检出全部指定错误。真实仓库的测试生成题则用历史缺陷版与参考修复版对照。

[变体生成](tools/verification/mutation_analysis.py) · [运行时评分](agent/verification/test_quality.py) · [独立判分器](evals/dev_acceptance/grader.py) · [10 个函数的强弱测试对照](evals/quality_acceptance.py)

### 模型超时或进程中断怎么办？

模型请求超时后，系统在剩余预算内检查已落盘的改动和公开验证结果。有足够证据时可以完成，证据不足时保留失败或阻塞状态。可选断点恢复会记录工具调用意图和执行结果。遇到已记录调用、却无法确认是否执行成功的写操作，默认暂停，避免重复执行。

[请求预算](core/request_budget.py) · [超时收尾](agent/verification/closeout_guard.py) · [断点恢复](agent/persistence/) · [任务契约设计](docs/AGENT_CONTRACTS.md)

## 真实仓库对照实验

从 pytest、Sphinx、seaborn、pylint、Flask、xarray 和 Requests 选取 90 道任务。45 道修复题来自 SWE-bench 原始 issue，功能开发和测试生成题由历史提交衍生。样本偏向 pytest 和容易复现的仓库，成绩仅适用于这批自建任务。

### 三组 Agent 如何查文件、改代码和结束任务？

以“找到出错的函数，改完后跑公开测试”为例，三组拿到相同的用户需求，模型能发出的动作和宿主程序承担的职责不同。

| 环节 | mini-SWE-agent | 项目内纯 ReAct | 项目完整架构 |
| --- | --- | --- | --- |
| 查找与修改 | 只有 `bash`，模型自行组织搜索、读取和修改命令 | `ls`、`find`、`grep`、`read` 定位，`edit`、`write` 修改 | 共享左侧文件工具，按当前计划步骤限制操作范围 |
| 运行测试 | 通过 Bash 调用容器内的公开验证命令 | 模型自行决定是否调用 `run_tests` | `run_tests` 记录工作区版本和验证结果，按任务要求检查交付证据 |
| 结束任务 | 单独执行 `echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` 提交工作区 | 模型调用 `goal_complete` 自报结束，可直接交给独立判分器 | `complete_task` 登记分步产物，`goal_complete` 和自动收尾共用完成检查 |
| 写入边界 | 断网 Docker 容器内可写任务目录，最后审计文件差异 | 工具执行前检查共同文件范围，保护已有测试，可记录被拦截的尝试 | 共用文件保护，额外执行阶段约束并核对交付记录 |

**项目内对照**保留两组的读写和测试能力，均关闭任意 Shell 与自动 Git 提交，用来观察加入计划、执行约束和验收后的整体变化。**外部对照**保留 mini 的 Bash 操作方式，比较两套系统实际交付的工作区。三组最终都由独立判分器检查。mini 只统计最终越界文件，无法与内部工具拦截次数直接比较。

真实仓库任务由题库给出工作流，完整组从 `repository_spec()` 构造计划。90 题结果无法单独说明意图识别、文件探索或抽样变异测试贡献了多少。

[mini 适配器](evals/dev_acceptance/mini_swe_worker.py) · [ReAct 工具白名单](evals/dev_acceptance/react_control.py) · [完整组工具配置](evals/dev_acceptance/repository_runtime.py)

### 首轮 90 题：同一套基础工具，改变任务执行和验收方式

两组使用相同模型和题面，每题预算为 600 秒、100 步、最多 8 轮迭代。

| 首轮独立判分 | 纯 ReAct | 完整架构 |
| --- | ---: | ---: |
| 缺陷修复 | 24/45 | 26/45 |
| 功能开发 | 12/14 | 11/14 |
| 测试生成 | 23/31 | 27/31 |
| **合计** | **59/90（65.6%）** | **64/90（71.1%）** |

两组都通过 54 题，仅完整架构通过 10 题，仅 ReAct 通过 5 题。按首轮预选 90 题计，保留超时和策略排除项，差值为 **+5.6 个百分点**，配对精确检验 p≈0.30。这个结果支持继续研究测试生成，尚不足以断言架构普遍提高通过率。

**运行时批准完成和独立判分是两件事。** Agent 运行时只能利用公开证据。评测结束后，独立判分器在工作区副本上检查隐藏行为测试、文件范围和交付物。修复题允许不同实现通过同一组行为检查。测试生成题还检查新测试能否发现预设错误。

[对照设计与任务来源](evals/dev_acceptance/WHOLE_AGENT_AB.md) · [首轮结果 JSON](docs/results/whole_agent_ab01_round1_review.json) · [重复运行与外部基线](docs/EVALUATION.md)

### 与 mini-SWE-agent 的三组对照

从首轮 90 题中排除策略限制项 `pylint-5743`，取三组都有独立判分的 **89 题**。mini-SWE-agent 使用 v2.4.6 官方 `DefaultAgent`，适配层复用本项目的模型客户端和请求预算。6 题来自预实验，另补跑 83 题。

| 同一批 89 题 | mini-SWE-agent | 纯 ReAct | 完整架构 |
| --- | ---: | ---: | ---: |
| 独立判分通过 | 58/89（65.2%） | 59/89（66.3%） | **64/89（71.9%）** |
| 工作流报告完成 | 85 | 85 | 88 |
| 报告完成但独立判分失败 | 29 | 27 | 25 |
| 最终工作区存在越界修改 | 7 | 0 | 0 |

**工作流报告完成后，仍有多少交付经不起独立检查？** 完整架构中有 25 次，说明公开验证仍有盲区。mini 的 7 次越界都涉及已有测试文件。项目内两组共用文件边界，因此两组都记录到 0 次最终越界。工具接口和文件权限同时变化，单凭这组数字无法分出各自的贡献。

完整架构单独通过 9 题，mini 单独通过 3 题（探索性配对检验 p≈0.146）。只看三组都没超时的 80 题，mini 通过 52 题，纯 ReAct 通过 54 题，完整架构通过 55 题。各组跨批次运行，并发和工具接口有差异，现有数据不足以证明完整架构优于 mini。

[三组对照与越界案例](evals/dev_acceptance/WHOLE_AGENT_AB.md) · [89 题复核 JSON](docs/results/mini_swe_expansion89_final_review.json)

## 实验中发现了什么

### 为什么什么都不改也能通过？

在早期 58 题单文件开发集上，先用四组已知答案检查评测系统。前两组直接检查判分器，后两组走完整的工作区创建、任务执行和判分流程。

| 检查对象 | 输入 | 隔离后通过数 |
| --- | --- | ---: |
| 判分器下界 | 保留原始缺陷（buggy） | 0/58 |
| 判分器上界 | 使用参考修复（gold） | 58/58 |
| 执行链路下界 | 空操作 Agent（no-op）直接结束 | 0/58 |
| 执行链路上界 | 参考 Agent（oracle）写入标准答案 | 58/58 |

第一次校验时，空操作竟然能过，参考答案也会失败。按“故障版 → 参考版 → 故障版”重跑，同一份故障代码两次判分相反。原因是参考版修改了进程共享的 Python Logger，后面的任务继承了它的状态。改为每道题、每种条件各起一个子进程后，四组结果才符合预期。

[判分器控制实验](evals/negative_controls.py) · [控制实验自身的回归测试](evals/tests/test_negative_controls.py)

### 一道题超时了，模型到底在做什么？

早期一轮实验中，17 道失败题都没有触发重复调用检测。我把工具轨迹按时间串起来，分别记录最后一次写入、后续验证和终止原因，再决定要改哪里。

| 轨迹信号 | 如何处理 |
| --- | --- |
| 到达时间上限 / 全程没有写入 | 分开统计 `timeout` 和 `no_mutation`，保留超时前的最后一个动作 |
| 写完后没跑测试 / 跑了仍失败 | 分别标为 `no_test_after_edit` 和 `test_still_fail`。单独统计复现脚本，方便回查模型做过哪些验证 |
| 连续多轮只输出文字，没有工具调用 | 早期评测驱动器先提醒一次，要求采取具体行动或报告阻塞。下一轮仍空转就以 `stalled` 结束 |

**检测器也会误报。** 最初记录轨迹时，工具还没执行完就把步骤写入磁盘，正常调用被记成了空列表。修复后只保存已经结束的步骤，撤回基于旧轨迹的空转统计。空转提醒保留在评测驱动器里，实际能节省多少轮仍待测量。

[轨迹分类](evals/failure_taxonomy.py) · [空转决策](evals/runner/stall_guard.py) · [轨迹一致性检查](evals/tests/test_trace_integrity.py)

### 旧成绩为什么作废？

在同一批 58 道题上，Agent 最初通过了 43 题（74.1%）。复查调用记录时发现，49 道题出现过联网行为，包括下载依赖、搜索和抓取页面。无法确定哪些解答受益于外部信息，因此废弃这次成绩。断网重跑通过 **38/58**。此后真实仓库对照的测试与隐藏判分在禁网 Docker 容器中运行。

另外还单独测试过收尾提醒：模型输出结束语时，提示它调用完成工具。两组都是 **43/58**，其中 3 道由失败转为通过，另 3 道反向变化。提醒默认关闭。详细数字见[历史实验记录](docs/EVALUATION.md#7-历史阶段2026-10-旧-58-题单文件任务已作废被取代)，原始日志未公开。

### 写权限拦住了越界，为什么仍会改错文件？

假设仓库里有 `legacy/parser.py` 和 `src/parser.py`，两个文件都定义了 `parse`。如果定位阶段误选了旧版，后面的写工具即使严格执行授权，也可能把改动写进错误的文件。

我把这条链路拆成三段做[离线故障注入](docs/results/scope_ablation_p3_final_review.json)。在授权正确的前提下，写工具拒绝了 150/150 次越界写入，允许了 90/90 次合法写入。但在上游，阶段路径登记只拦下 180/210 个错误候选，测试对象绑定只拦下 120/150 个错误候选。两处各漏掉 30 个案例。因此还需要检查从哪里读到了文件、哪个模块导入了它，以及测试实际调用的是哪个对象。

### 加一道检查，具体拦下了什么？

为了把模型随机性和程序行为分开，我在 30 个自建业务域中构造固定工作区，使用真实工具和 pytest 做离线对照。下面三个实验均未调用模型 API。表中第一行的 30/30 衡量双版本检查拦截弱测试的能力。抽样变异测试另行验证。

| 实验 | 观察结果 |
| --- | --- |
| [测试有效性](docs/results/paired_ablation_p1_final_review.json) | 基础检查放行了 30 个只覆盖旧行为的弱测试。加入双版本检查后，额外拒绝 30/30 个弱测试，保留 60/60 个有效测试。实验另用等价实现检查是否误拒 |
| [注入模型超时](docs/results/closeout_ablation_p2_final_review.json) | 90 个证据齐全的状态全部完成，180 个不应完成的状态均未被错误批准。这个实验只测超时后的决策 |
| [完成检查的漏洞](docs/results/gate_ablation_p0_final_review.json) | 先登记修改，再从外部还原文件，最后跑通旧行为测试。30/30 个案例被错误放行，暴露出历史步骤回执与当前文件可能不一致的问题 |

另一次[意图路由实验](docs/EVALUATION.md)覆盖 80 个自建场景和 10 次重复请求。历史实跑中，聊天、追问、执行三类决策命中 **88/90**，进一步检查目标、范围和验收条件后通过 **78/90**。选对任务类型后，仍可能选错文件或漏掉交付要求。

## 本地验证与复核

```powershell
# 快速验证多行输入和任务分派，无需模型密钥
.venv\Scripts\python.exe -m pytest -q agent/tests/test_cli_input.py tests/test_structured_discovery.py -k cli

# 离线比较 10 个函数的弱测试和强测试。每次指定新的报告文件名。
.venv\Scripts\python.exe -m evals.quality_acceptance --output evals/reports/readme/quality.json

# 离线检查 6 道开发题的判分器
.venv\Scripts\python.exe -m evals.dev_acceptance.run --self-check

# 完整回归
.venv\Scripts\python.exe -m pytest -q
```

[聚合报告与校验清单](docs/results/README.md)可用于复核数字。90 题重跑还需要 Docker、仓库缓存、任务清单和模型额度。原始轨迹、隐藏测试和部分预注册材料未公开。离线消融依赖冻结的源码指纹，当前版本直接重跑可能被拒绝。详见[评测协议与复现条件](docs/EVALUATION.md)。

## 源码导航

| 想了解的问题 | 从这里读起 |
| --- | --- |
| 一句话如何变成任务计划？ | [CLI](agent/cli.py) → [会话路由](agent/routing/structured_turn.py) → [意图解析](intent/interpretation.py) → [任务规划](agent/planning/) |
| 谁能改哪些文件？ | [工具分发](agent/runtime/tool_dispatch.py) · [权限检查](agent/safety/) · [范围控制实验](docs/results/scope_ablation_p3_final_review.json) |
| 谁决定任务结束？ | [执行循环](agent/runtime/goal_runner.py) · [验证工具](tools/verification/) · [交付检查](agent/verification/) |
| 如何检查评测是否可信？ | [判分器与控制实验](evals/dev_acceptance/README.md) · [已知缺陷与复现记录](docs/P0_P1_SYSTEM_AUDIT.md) |

## 项目说明

个人研究项目，面向单用户、本地可信工作区。开发和文档使用 AI 编码助手协作完成，作者负责设计取舍、实验与结果解释。代码中沿用早期代号 OpenClaw 的配置前缀和数据目录。项目代码采用 [MIT 许可证](LICENSE)，上游仓库和数据集保留各自的许可与署名。

### English summary

A Python coding agent for bug fixes, feature work and test generation. The runtime checks write scope, task receipts and verification results before accepting a delivery. On 90 selected repository tasks, the full agent passed 64 and the ReAct baseline passed 59 (paired exact p≈0.30). The [evaluation notes](docs/EVALUATION.md) cover task selection, negative results and reproduction limits.
