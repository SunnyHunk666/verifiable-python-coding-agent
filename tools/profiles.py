"""工具档位 —— 同一套工具，按运行场景装配子集。

## 为什么需要它

16 个工具的 schema 是 **8781 字符 ≈ 2927 token**，而它是**每次请求都要
重发**的静态前缀。58 题主实验（1889 次调用、2570 万输入 token）里，
单次平均输入 13610 token —— 光工具说明书就占 **21.5%**。

档位不是「删功能」。「精简」和「删能力」是两件事：
    - 评测默认断网（`tools/execution/offline.py`，2026-10-30 才真正实现）—— search 无从下手
      ⚠️ 这句话以前写的是「评测沙盒里没有网络」，但那时**根本没有人断过网**：
      58 题基线里有 22 道真的访问了外网，至少 3 道 curl 到了本题的 PR 补丁。
      「沙盒没网」曾经只是一个假设，不是事实 —— 现在它有开关、有测试、进报告了。
    - 没有坐在旁边的人 —— ask_user 无人回答（5 次调用全在 intent 赛道）
    - 会话跑完即销毁 —— memory_* 无物可存（write/search/list 0 次调用）
这些工具不是坏了，是**不属于这个场景**。把场景差异写进装配层，
比每次跑评测都交一遍它们的说明书要诚实。

## lean 摘谁（依据：160 条历史轨迹实测，2026-10-29）

    bash 1017/154  write 502/146  read 454/157  edit 170/85   ls 153/117
    goal_complete 91/84  grep 29/21  find 25/25  ask_user 5/5  memory_read 2/2
    从未调用：git_commit / memory_list / memory_search / memory_write / run_tests / search

    ✅ 摘掉（合计 2470 字符 ≈ 823 token，占单次平均输入 6.0%）
        memory_read 314    评测里记忆库是空的/是占位文本，读了只有噪声
        memory_write 805   会话即焚，写了没人读；而且是全项目第 3 大的 schema
        memory_search 339  同上
        memory_list 180    同上
        search 354         评测默认断网（tools/execution/offline.py）。注意：这条理由在
                           2026-10-30 之前是**假的**——当时并没有断网，
                           模型真的用 search/curl 抄过答案
        git_commit 478     与 goal_complete 收工时的自动提交**功能重复**，0 次调用

    ❌ 不摘
        ls / find / grep    高频且便宜（295/384/518）。用 bash 也能干同样的活，
                            但那是把「模型要写的命令」换成了「模型要猜的语法」，
                            省下的 token 会用失败重试还回去。
        run_tests           0 次调用**不是**它没用，是 bug —— 模型的验证被
                            bash python -m pytest 吸收了。它仍是验证闸门唯一
                            的结构化通道，删掉等于把闸门的依据抽掉。
                            该修的是「为什么模型不走它」，不是让它消失。
        ask_user            评测里摘掉，intent 赛道就没法测澄清了。
        goal_complete       出口工具，永不可摘（PROTECTED）。

## 默认是 full

加档位这件事本身**不改变任何现有行为**：默认 full = 空差集。
要用 lean 就显式设 `OPENCLAW_TOOL_PROFILE=lean`。这样基线数字不会因为
一次「优化」而悄悄变了 —— 变了就不是同一组对照。
"""

from __future__ import annotations

import os

from tools import Tool

ENV_VAR = "OPENCLAW_TOOL_PROFILE"

# 每个档位 = 「从全量里摘掉的名字」。空集 = 全量。
PROFILES: dict[str, frozenset[str]] = {
    "full": frozenset(),
    "lean": frozenset({
        "memory_read",
        "memory_write",
        "memory_search",
        "memory_list",
        "search",
        "git_commit",
    }),
}

# 无论哪个档位都不能摘：摘了 agent 就没有合法的收工方式，
# 只能一路空转到预算耗尽（见 WORKLOG「终止分类与合法出口」）。
PROTECTED = frozenset({"goal_complete", "complete_task"})


def profile_name(default: str = "full") -> str:
    """当前档位名。环境变量非法时回退到 default，并说明原因。"""
    raw = (os.environ.get(ENV_VAR) or "").strip().lower()
    if not raw:
        return default
    return raw if raw in PROFILES else default


def dropped_names(name: str | None = None) -> frozenset[str]:
    name = name or profile_name()
    return PROFILES.get(name, frozenset()) - PROTECTED


def apply_profile(
    tools: list[Tool], name: str | None = None
) -> tuple[list[Tool], list[Tool]]:
    """按档位切分工具，返回 (保留, 摘掉)。

    顺序保持不变 —— schema 的字节序也是 prompt 前缀的一部分，
    重排会让缓存前缀失效（见 core/llm_client 里关于静态前缀的说明）。
    """
    drop = dropped_names(name)
    kept = [t for t in tools if t.name not in drop]
    removed = [t for t in tools if t.name in drop]
    return kept, removed


def schema_chars(tools: list[Tool]) -> int:
    """这组工具的 schema 有多大（字符）。用于对照报告，不是估算。"""
    import json

    return sum(len(json.dumps(t.to_llm_format(), ensure_ascii=False)) for t in tools)
