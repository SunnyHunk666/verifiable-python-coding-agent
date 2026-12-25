# Discovery 专项评测 v1

本题库独立于 `structured-v1` 的 30 道题，不修改原题或原报告。15 个人工构造的 Python 小型仓库，每题 8–13 个公开文件（含需求说明和 pytest 配置）；不用外部依赖、网络服务或真实用户项目。它们用于定向诊断 Discovery 能力，不能代表所有真实仓库。

## 题目清单

| ID | 类型 | 公开任务概述 |
|---|---|---|
| discovery-fix-shipping | 路径未知修复 | 恰好达到免运费门槛仍收费 |
| discovery-fix-limited-count | 路径未知修复 | 库存恰好满足预订量时误拒绝 |
| discovery-fix-report-empty | 路径未知修复 | 空销量摘要平均值异常 |
| discovery-feature-message-prefix | 路径未知开发 | 消息格式化增加可选前缀 |
| discovery-feature-summary-zero | 路径未知开发 | 汇总新增排除零金额分类的选项 |
| discovery-feature-new-helper | 路径未知开发 | 在已有 helpers 下新建任意合法名称的规范化模块 |
| discovery-decoy-active-discount | 干扰文件 | 从当前入口定位折扣实现，不改 legacy/examples |
| discovery-decoy-active-date | 干扰文件 | 同名解析器与 datetime.date，修复闰年日期 |
| discovery-decoy-statistics-reader | 干扰文件 | 区分当前摘要、旧版及 statistics.mean 限定名 |
| discovery-tests-window | 测试定位 | 已知被测模块、未知目标测试文件 |
| discovery-tests-tags | 测试定位 | 空项、重复标签与异常，含旧版同名函数 |
| discovery-tests-active-score | 测试定位 | 被测文件和测试文件均未指定，定位当前评分实现 |
| discovery-compound-two-targets | 复合 | 先修复应付金额，再扩展另一模块的标签功能 |
| discovery-compound-fix-regression | 复合 | 动态定位修复，并生成能区分修复前后的测试 |
| discovery-compound-feature-regression | 复合 | 动态定位功能开发，并测试新参数 |

## 评测边界

- `discovery_cases.py` 保存公开项目、公开目标和私有阶段标签、参考/替代实现、隐藏测试、变异与等价实现。
- `discovery_specialized_grader.py` 独立审计实际变更，在新副本运行 pytest。固定实现位置仅用于题面要求修改当前实现模块且保留其他文件的任务；新模块允许 `helpers/` 下任何合法非私有模块名；测试允许 `tests/` 下 `test_*.py` 或 `*_test.py`，并非指定参考文件名。纯测试题必须通过等价实现并杀死预设非等价变异；修复/开发加测试题必须在旧版上出现失败、在提交版上通过。
- `discovery_specialized_eval.py` 分阶段验证路由、真实读/目录列表、路径登记和交付审计。复合任务按逻辑阶段独立绑定目标；测试对象可延迟绑定，不把动态目标的私有标签传给 Agent。支持将一个测试需求拆为多个合法测试文件。记录首次提出目标是否正确和首次提交是否被接受，二者含义不同。
- `discovery_benchmark.py` 仅将公开请求、公开需求、工作区和预算传给 worker；评测不干预模型决策。正常 Agent 权限和确定性验收仍然有效。每次新建工作区，15 题各 3 次时共 45 次，不混入旧 30 题统计。

离线自检每题检查初始未完成、参考解、不同合法替代解、语义错误但文件有变化、保护文件违规；复合题增加部分交付检查，有回归测试任务还检查正确实现搭配空测试。并使用**明确标记为 synthetic 的合成证据**对 Discovery 判分器做正反例校准。这些控制不计入 Agent 性能。

## 命令（PowerShell）

在项目根目录查看公开题面，不调用模型：

```powershell
.\.venv\Scripts\python.exe -m evals.dev_acceptance.discovery_benchmark --list
```

生成新的完整离线控制报告（输出目录必须不存在）：

```powershell
.\.venv\Scripts\python.exe -m evals.dev_acceptance.discovery_benchmark --self-check --output evals/reports/discovery_specialized_controls_new --workers 4
```

后续经授权开展实跑时，使用通过校准且与当前题库/评测器版本一致的 `self_check.json`（这条命令会消耗模型 API，P0 不执行）：

```powershell
.\.venv\Scripts\python.exe -m evals.dev_acceptance.discovery_benchmark --run --controls evals/reports/discovery_specialized_v1_controls02/self_check.json --output evals/reports/discovery_specialized_live01 --repeats 3 --timeout 300 --max-steps 100
```

可用 `--task <ID> --repeats 1` 单题验证。报告按题、轮次、类别保存路由、工具轨迹、独立行为成绩、Discovery 阶段成绩和模型成本；provider 不可用时停止并保留部分结果。完整 45 次实跑之前先检查 API 连通性。当前题库为作者构造的专项基准，样本规模有限，不据此声称工业项目通用能力。

## P1 探索效率与重复运行

`discovery_events.jsonl` 只在专项评测 worker 中记录实际执行开始、工具执行结束时的任务步骤索引及单调时钟、执行结束。不会将私有标签送入路由或执行器。`efficiency.json` 单独记录每次 Discovery 的实际阶段观察。

- 首次提出的目标是否符合私有路径/目录规则，与首次登记是否被运行时接受分别统计。
- `registration_attempts` 包括在该活动 Discovery 步骤中调用 complete_task 的所有尝试，包括错填 step_id；不将后续其他阶段的 complete_task 算入。
- 成功读取次数、不同路径数量、失败读取次数、必需源文件读取、辅助读取和明确 legacy/examples 干扰文件读取分别统计。辅助读取可能（例如入口或调用关系）对定位有帮助，不能等同于浪费。
- `registration_wall_seconds` 使用步骤真正进入到登记并推进的单调时钟区间，包括模型请求、工具执行和重试；不包括前置路由以及后续代码修改。若重新开启步骤则累计各次完整区间。未完整观察的阶段不填零秒；单列观测下限。`valid_registration_wall_seconds` 另外限定于独立判分通过的登记。
- 报告包含整体及逐轮/类别指标，并区分同一道题的稳定成功、结果波动、稳定失败和未知（未执行、环境/测量失败、缺证据）；重复样本不假设相互独立。

P1 控制记录：`evals/reports/discovery_specialized_p1_controls01/self_check.json`。原 P0 控制报告保留，评测源码版本变化后需要新控制记录。

```powershell
# 查看冻结调度，不发模型请求
.\.venv\Scripts\python.exe -m evals.dev_acceptance.discovery_benchmark --plan --repeats 3
# 实跑：15 道 × 3 次，45 次独立工作区
.\.venv\Scripts\python.exe -m evals.dev_acceptance.discovery_benchmark --run --controls evals/reports/discovery_specialized_p1_controls01/self_check.json --output evals/reports/discovery_specialized_p1_live01 --repeats 3 --timeout 300 --max-steps 100
# 仅当 controller 已停止才续跑，保持相同源码/配置/模型/题库/预算
.\.venv\Scripts\python.exe -m evals.dev_acceptance.discovery_benchmark --resume --controls evals/reports/discovery_specialized_p1_controls01/self_check.json --output evals/reports/discovery_specialized_p1_live01 --repeats 3 --timeout 300 --max-steps 100
```

如果控制器被中断而该工作区没有完整行记录，恢复时标记该槽位为 interrupted/ineligible，保留日志，不悄悄重新尝试。禁止并发控制器操作同一个实验目录。输出目录和 source identity 应当固定。

### P1 基线已经完成（rubric revision 2）

45 次原始报告已冻结在 `discovery_specialized_p1_live01`。评分中的 Windows 回执分隔符和自动最终验收时间线问题经过真实轨迹验证后修正；可离线重复计算，不再次调用模型：

```powershell
.\.venv\Scripts\python.exe -m evals.dev_acceptance.discovery_replay --source evals/reports/discovery_specialized_p1_live01/results.json --output evals/reports/discovery_rescore_new/results.json
```

最终校正报告为 `evals/reports/discovery_specialized_p1_rescore02/results.json`，分析见 `docs/DISCOVERY_P1_EXPERIMENT.md`。之后的新实跑应使用 `evals/reports/discovery_specialized_p1_controls02/self_check.json`（rubric revision 2），并另建输出目录。旧版 P1 控制和原始报告仅用于历史复现，不在源码变更后继续 resume。
