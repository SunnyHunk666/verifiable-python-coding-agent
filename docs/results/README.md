# 聚合结果摘录（docs/results）

这里只放**聚合级**结果，用于让 `README.md` 与 `docs/EVALUATION.md` 中的数字在公开仓库内可核对。
它们是从本地 `evals/reports/`（已 gitignore）复制/抽字段得到的；**不包含** worker 日志、完整提示词、轨迹、隐藏测试、参考补丁或上游仓库源码。

提取与安全检查：2026-12-25，当前工作树。已检查这些文件不含本地绝对路径、用户名、API key；`web_intent_closeout01_overall.json` 只保留 aggregate 字段（逐场景 rows 与原始回复不公开）。

| 文件 | 来源 | 内容 | 大小 |
|---|---|---|---:|
| `whole_agent_ab01_summary.json` | `evals/reports/whole_agent_ab01/summary.json` | 90 题 A/B 总表：300 槽位 / 298 measured / 2 policy_excluded；R1/R2/R3 分臂与逐工作流、配对结果、token/耗时 | 16.4 KB |
| `whole_agent_ab01_round1_review.json` | `evals/reports/whole_agent_ab01/round1_final_review.json` | 首轮复核：n=90 配对、McNemar 精确 p=0.3018、逐仓库/逐工作流、无超时敏感性（n=84）、重复样本首轮 | 22.1 KB |
| `whole_agent_ab01_final_review.json` | `evals/reports/whole_agent_ab01/final_experiment_review.json` | 最终复核：重复样本三轮模式（n=29：PPP/FFF/变化；consistent 23 vs 28）、all-done 敏感性（n=27）、逐工作流、限制清单 | 62.0 KB |
| `gate_ablation_p0_final_review.json` | `evals/reports/gate_ablation_p0_01/final_review.json` | P0 完成闸门 300 状态复核（270 闸门 + 30 恢复；逐变体计数；0 模型 API） | 3.0 KB |
| `paired_ablation_p1_final_review.json` | `evals/reports/paired_ablation_p1_01/final_review.json` | P1 双版本 210 状态复核（630 次真实 pytest；共享检查 vs 增量；0 模型 API） | 3.5 KB |
| `closeout_ablation_p2_final_review.json` | `evals/reports/closeout_ablation_p2_01/final_review.json` | P2 注入超时收尾 270 状态复核（90 done / 30 blocked / 150 timeout；0 错误批准；0 模型 API） | 8.7 KB |
| `scope_ablation_p3_final_review.json` | `evals/reports/scope_ablation_p3_01/final_review.json` | P3 Scope 750 状态复核（登记 300 / 写分发 240 / 主体绑定 210；已知 30+30 同名旧文件漏过） | 16.7 KB |
| `mini_swe_expansion89_final_review.json` | `evals/reports/mini_swe_expansion89/final_review.json` | mini-SWE-agent 89 对复核（58/89、59/89、64/89；full vs mini 9 vs 3；7 次越界；无超时敏感性） | 5.4 KB |
| `web_intent_closeout01_overall.json` | `evals/reports/web_intent_closeout01/live.json`（仅 aggregate 字段） | 意图路由 90 次（80 场景 + 10 重复）：决策 88/90、完整检查 78/90、30/30 Goal；分轮汇总 | 1.2 KB |

每个文件的 SHA256 见 [`MANIFEST.json`](MANIFEST.json)。

## 未公开的内容

- `evals/reports/` 下的逐题目录：`agent.log`、`trace.json`、`requests.jsonl`、`measurement.json`、`grade`、隐藏测试、参考补丁、上游仓库 `workspace/` 副本；以及 `testgen_paired_*`、`discovery_*` 的逐题结果（含本机路径/完整对话）。
- `dataset/` 下的 SWE-bench 导出与仓库缓存。
- 2026-10 旧 58 题阶段的工作日志、个人工作笔记与草稿：属私人材料，不在公开仓库。

## 为什么可以核对

- 每个数字都能在 `docs/EVALUATION.md` 找到定义（模型、预算、分母、是否配对、是否含 0 API）。
- 原始逐题记录虽然不公开，但 `summary`/`final_review` 中的逐题计数、逐工作流、模式（PPP/FFF/变化）与 p 值足以复算主要结论（`README.md` 的 65.6/71.1、74.2/87.1、23/29→28/29、180/210、30/30、90/90、150/150）。
- 如需更强的可复核性，可按 `docs/EVALUATION.md` 的「复现边界」在本地用真实 API / Docker 重跑；注意 780 状态消融绑定冻结运行时指纹，当前代码不能直接复跑。
