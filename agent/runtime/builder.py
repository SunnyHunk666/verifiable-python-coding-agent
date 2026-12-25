"""Build an Agent runtime with its ReAct nodes, memory, and tool registry."""
from __future__ import annotations

import os
from pathlib import Path

from agent.runtime.agent_runtime import AgentRuntime
from agent.runtime.chat_node import ChatNode
from agent.runtime.conversation_memory import make_conversation_memory, make_memory_index_reader
from agent.runtime.goal_completion import make_goal_complete_tool
from agent.runtime.goal_state import GoalState
from agent.runtime.system_prompt import build_system_prompt
from agent.runtime.tool_call_node import ToolCallNode
from agent.runtime.tool_dispatch import configure_tool_dispatch
from agent.runtime.tool_result_hooks import make_tool_result_hook
from core.context import new_context
from core.node import Flow
from memory import MemoryManager
from memory.utils import _make_memory_tools
from tools import get_tools, ToolExecutor
from tools.git_tools import make_git_commit_tool


def _build_agent(cwd: Path, project_root: Path) -> AgentRuntime:
    """初始化 agent 运行时：记忆 / 工具 / Flow 编排。

    run_chat（交互模式）和 make_real_runner（评测模式）共用这一套初始化，
    差别只在「谁驱动 goal 循环、怎么收集指标」。

    Args:
        cwd: 工作目录，工具相对路径与 system prompt 中的 {cwd} 都基于它。
        project_root: 项目根，记忆系统（MemoryManager/ConversationMemory）与
            git 提交工具用它定位 memory/ 与 .git。
    """
    # ---- 初始化记忆系统 ----
    memory_manager = MemoryManager(project_root)

    final_system_prompt = build_system_prompt(cwd)

    # ---- 验证账本：goal_complete 的判据来源 ----
    # 账本在 ctx 建立之后登记（见下面 new_context() 之后的赋值）。
    # 这里先建对象，避免 _build_agent 中途失败时留下半初始化状态。
    from tools.verification.run_tests import VerifyLedger
    ledger = VerifyLedger()

    # ---- goal 状态与工具执行器 ----
    goal = GoalState()
    executor = ToolExecutor()
    configure_tool_dispatch(executor, goal, ledger, lambda: ctx, memory_manager)

    executor.after_execute = make_tool_result_hook(project_root, goal, ledger, lambda: ctx)
    goal_tool = make_goal_complete_tool(goal, project_root, ledger)
    executor.tools.append(goal_tool)
    executor.tool_map[goal_tool.name] = goal_tool
    from agent.runtime.step_completion import make_complete_task_tool
    step_tool = make_complete_task_tool(goal, ledger)
    executor.tools.append(step_tool)
    executor.tool_map[step_tool.name] = step_tool

    # ---- 注册受控 git 提交工具（只暴露 message，内部只做本地 add+commit）----
    git_commit_tool = make_git_commit_tool(project_root)
    executor.tools.append(git_commit_tool)
    executor.tool_map[git_commit_tool.name] = git_commit_tool

    # ---- 注册 run_tests：任务中途就能要一次真实验证反馈 ----
    # 在此之前，验证只在提交那一刻发生，agent 全程靠猜。有了它，
    # 循环才闭合：改 → 跑 → 看失败原文 → 再改。
    from agent.verification.task_tests import make_task_run_tests_tool
    run_tests_tool = make_task_run_tests_tool(project_root, goal, ledger, lambda: ctx, memory_manager)
    from agent.runtime.script_runtime import make_run_project_tool
    from tools.verification.verification_cache import runtime_excludes
    script_tool = make_run_project_tool(goal, ledger, lambda: ctx, lambda: runtime_excludes(ctx, memory_manager))
    executor.tools.append(run_tests_tool)
    executor.tool_map[run_tests_tool.name] = run_tests_tool

    from tools.execution.scratch import make_calculate_tool, make_scratch_check_tool
    calculate_tool = make_calculate_tool()
    scratch_tool = make_scratch_check_tool(goal, ledger)

    # ---- 注册 ask_user：信息不足时的澄清手段 ----
    # 在此之前模型手里 15 个工具没有一个能问人 —— 想澄清也做不到，
    # 只能硬猜一个意图然后动手。「澄清依赖大模型本身」这句话之所以虚，
    # 根子在这里：不是模型不问，是系统没给它问的手段。
    from tools.ask_user import make_ask_user_tool
    ask_counter: dict = {}
    ask_user_tool = make_ask_user_tool(ask_counter)
    executor.tools.append(ask_user_tool)
    executor.tool_map[ask_user_tool.name] = ask_user_tool

    # ---- 初始化短期对话记忆（带压缩回调） ----
    conv_mem = make_conversation_memory(project_root, memory_manager)

    # ---- 建立本次运行的上下文（ChatNode / ToolCallNode 显式持有它）----
    # new_context() 同时把兼容层 shared 指向这里 —— evals/examples 里
    # 既有的 shared[...] 写法不需要跟着改，但它已经不再是「进程状态」。
    ctx = new_context()
    ctx["test_quality_enabled"] = os.environ.get("OPENCLAW_TEST_QUALITY", "1").strip().lower() not in {"0", "false", "off"}
    ctx["conv_mem"] = conv_mem
    ctx["goal"] = goal
    ctx["cwd"] = cwd
    ctx["memory_manager"] = memory_manager
    # ---- 工具装配：先组全量，再按档位裁剪 ----
    # ⚠️ executor 与 ctx["tools"] 必须是**同一份**决定。
    # executor 管「怎么执行」，ctx["tools"] 管「LLM 看得见哪些工具」，
    # 两边不一致就会出现两种病：
    #   ① 只注册进 executor → 模型不知道它存在。踩过：run_tests 形同虚设，
    #      全程用 bash 手敲 pytest，功能接好了但从没被告诉过。
    #   ② 只放进 ctx["tools"] → 模型调了就报「工具不存在」，
    #      白耗一轮，还被记成 hallucinated_tool（假的幻觉）。
    from tools.profiles import apply_profile, profile_name
    _all_tools = (
        list(get_tools())
        + [goal_tool, step_tool, git_commit_tool, run_tests_tool, ask_user_tool, calculate_tool, scratch_tool, script_tool]
        + list(_make_memory_tools())
    )
    kept_tools, dropped_tools = apply_profile(_all_tools)

    # 断网模式（评测专用，见 tools/execution/offline.py）：出网工具连**选项**都不该给。
    # 和档位裁剪走同一条路 —— executor 与 ctx["tools"] 必须同时生效，
    # 只摘一边就会出现「模型看得见却调不通」或「调得通但模型不知道」。
    from tools.execution.offline import OFFLINE_TOOLS, enabled as _offline_enabled
    _offline = _offline_enabled()
    if _offline:
        _net_gone = [t for t in kept_tools if t.name in OFFLINE_TOOLS]
        if _net_gone:
            _names = {t.name for t in _net_gone}
            kept_tools = [t for t in kept_tools if t.name not in _names]
            dropped_tools = list(dropped_tools) + _net_gone

    if dropped_tools:
        _gone = {t.name for t in dropped_tools}
        executor.tools = [t for t in executor.tools if t.name not in _gone]
        executor.tool_map = {
            k: v for k, v in executor.tool_map.items() if k not in _gone
        }
    for t in kept_tools:
        # 前面那批（goal/git/run_tests/ask_user）已经注册过了，别重复 append
        if t.name not in executor.tool_map:
            executor.tools.append(t)
            executor.tool_map[t.name] = t
    ctx["tools"] = [t.to_llm_format() for t in kept_tools]
    # 档位与裁剪结果留在 ctx 上：报告里要能说明「这次跑的是哪个工具集」，
    # 否则 lean 和 full 的分数不可比却没人看得出来。
    ctx["tool_profile"] = profile_name()
    ctx["tools_dropped"] = sorted(t.name for t in dropped_tools)
    # 网络状态也要能被报告读到：同一批题，断网与否不是「同一组对照」。
    ctx["network"] = "off" if _offline else "on"
    # 提问计数按 goal 重置 —— 上一个目标问了 3 次，不该让下一个目标一上来
    # 就被拒（与 verify_ledger 同样的「按目标计」理由）。
    ctx["_ask_counter"] = ask_counter
    ctx["tool_executor"] = executor
    # 账本登记在 clear() 之后 —— 见上面建 ledger 处的说明
    ctx["verify_ledger"] = ledger
    ctx["system_prompt"] = final_system_prompt
    ctx["max_index_entries"] = memory_manager.max_index_entries
    ctx["_get_memory_index"] = make_memory_index_reader(memory_manager)

    # ---- Flow 编排 ----
    # 节点显式持有 ctx：之后即使全局当前上下文被切换（子 agent / 并行任务），
    # 这两个节点仍然只读写本次运行的状态。
    chat = ChatNode(ctx)
    tool_call = ToolCallNode(ctx)

    chat - "tool_call" >> tool_call
    tool_call - "chat" >> chat
    flow = Flow(chat)

    return AgentRuntime(
        flow=flow,
        goal=goal,
        conv_mem=conv_mem,
        executor=executor,
        memory_manager=memory_manager,
        system_prompt=final_system_prompt,
        context=ctx,
    )
