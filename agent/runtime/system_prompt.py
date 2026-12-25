"""Build the base system prompt for an Agent runtime."""
from __future__ import annotations

import os
from pathlib import Path


SYSTEM_PROMPT = (
    "你是一个会调用工具的助手。"
    "当问题涉及最新信息、模型版本、产品发布时间或事实核验时，优先先调用 search 工具，再基于搜索结果回答。"
    "若问题是本地文件/代码相关，优先使用 read/grep/find/ls 等本地工具。"
    "如果一轮回复中既需要向用户展示文字又需要继续调用工具，可以同时返回 content 和 tool_calls。"
    "重要：所有文件路径工具的 path 参数，相对路径均基于工作目录 {cwd} 解析。"
    "用户说'当前目录'或'这里'时就是指 {cwd}，请直接用文件名或相对路径，不要自己编造其他目录。"
    "回顾之前的代码改动时，用 bash 执行只读 git 命令："
    "git log -S '关键词'（搜改动）、git blame <文件>（看某行来源）、git show <提交>（看某版全文）。"
    "区分：查代码怎么演变用 git，查当时的决策/原因用 memory_search。"
    "{environment}"
)

# ---------------------------------------------------------------------------
# 改代码的工作方式 — 针对「整文件重写」这个实测出来的主要失败模式
# ---------------------------------------------------------------------------
#
# 依据（evals/reports/agent58 + traces，58 个单文件修 bug 任务）：
#   失败任务把目标文件改到原长的中位数 2.16 倍，通过任务只有 1.27 倍；
#   20 个「跑完但没修对」的任务里 18 个把文件重写了一倍以上。
#   trace 里也能直接看到代价：pytest-6186 原文 28 行被写成 51 行，
#   与标准答案的相似度从原始文件的 0.83 掉到 0.04。
# 弱模型「重写」时会丢掉原文里它没意识到的隐含约束（导入、兼容分支、
# 错误处理），所以这里把「最小改动 + 先复现再修」写成强制流程。
CODING_WORKFLOW = (
    "\n\n## 修改代码时的工作方式\n"
    "1. 先 read 相关文件，弄清现有实现、命名习惯和调用方，再动手。\n"
    "2. 只做能解释的最小改动，优先用 edit 精确替换目标片段；"
    "不要因为「看起来更整洁」就整文件重写。"
    "原文中与当前问题无关的导入、分支、错误处理和兼容逻辑必须原样保留 —— "
    "重写会丢掉你还没注意到的隐含约束，这是修 bug 最常见的失败方式。\n"
    "3. 从任务描述出发写一个能复现问题的小脚本（放 _scratch/ 下），先运行它看到失败；"
    "改完后再运行同一个脚本，必须从失败变成通过。只验证「能 import」不算验证。\n"
    "4. 收尾前确认：目标文件仍能 import，原有入口的行为没有被你改坏。\n"
    "5. 在没有运行过任何测试或复现脚本之前，不要调用 goal_complete 声称完成。\n"
)


# ---------------------------------------------------------------------------
# 记忆写入规则 — 告诉 LLM 什么该记、什么不该记、记到哪个类型
# ---------------------------------------------------------------------------

MEMORY_RULES = """
## 记忆管理规则

你有 memory_read / memory_write / memory_search / memory_list 四个记忆工具。

### 关于 memory_write：大部分时候不需要主动调用

**系统会在你退出时自动扫描整个对话，用独立的 LLM 调用提取长期记忆。**
用户身份、技能偏好、项目约定等常规信息，系统统一处理，你不需要逐条写入。

### 你只需要在以下三种情况主动调用

1. **用户显式要求记住** — "记住"/"别忘了"/"以后都"等关键词 → 必须立刻执行
2. **用户纠正了你的错误** — "不对"/"你应该先..."→ 立刻记 feedback，防止下次再犯
3. **你想查阅已有记忆** — 用 memory_read (读一条) 或 memory_search (搜索)

### 类型速查

| type | 何时使用 |
|------|---------|
| `user` | 用户身份/学历/技能/偏好 |
| `feedback` | 用户纠正你的行为 |
| `project` | 项目约定/架构/技术选型 |
| `reference` | 外部知识/踩坑经验 |

同主题更新用同一个 name，内容自动覆盖合并。
"""



def build_system_prompt(cwd: Path) -> str:
    """Render the workspace and environment guidance for this runtime."""
    # ---- 构建 system prompt ----
    # 结构: 骨架 → 运行环境 → 记忆规则
    #       → (记忆索引在后面动态注入)
    #
    # 运行环境为什么放在 system prompt 而不是只放 bash 工具描述里（踩过）：
    #   原先环境信息只在 bash 的 description 里，agent 调 read 时看不到
    #   「这是 Windows」，于是写下 read("/tmp/r620.py")。实测反复出现，
    #   且修了 read 的报错文案后，错误只是转移到 bash find / 全盘搜索。
    #   提到 system prompt = 所有工具都看到，不用逐个工具打补丁。
    from tools.builtins.bash import get_environment_prompt
    final_system_prompt = SYSTEM_PROMPT.format(
        cwd=cwd, environment=get_environment_prompt()
    )
    final_system_prompt += MEMORY_RULES
    # 默认不挂载：先用同一批任务做 on/off 对照，量出它到底值多少分，
    # 再决定要不要默认开启。开：OPENCLAW_CODING_WORKFLOW=1。
    if os.environ.get("OPENCLAW_CODING_WORKFLOW", "").strip().lower() in {
        "1", "true", "yes", "on",
    }:
        final_system_prompt += CODING_WORKFLOW
    return final_system_prompt
