"""Read terminal input, approve tasks, and drive interactive sessions."""
from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from agent.planning.decisions import Chat
from agent.runtime.agent_runtime import AgentRuntime
from agent.runtime.builder import _build_agent
from agent.runtime.goal_runner import run_goal
from memory.utils import _detect_memory_triggers, _finalize_session


def _set_goal_mode(runtime: "AgentRuntime", active: bool) -> None:
    """切换「普通对话 / goal」两种工具可见性。

    为什么不只靠 executor 的守卫：守卫能拦住写操作，但模型仍然看得见
    write/edit 这些工具，会先尝试、被拒绝、再换一条路 —— 每一轮都是
    白花的 token。入口和执行两层一起收，模型才不会对着墙撞。

    executor.tool_map 保持全量：被隐藏的工具如果被模型凭空调用（幻觉），
    守卫仍然会拒绝，返回的是明确的「只读模式」而不是「工具不存在」，
    排查时更容易看出是权限问题还是工具没注册。
    """
    from tools.mutation import visible_tools

    runtime.context["tools"] = [
        t.to_llm_format()
        for t in visible_tools(runtime.executor.tools, active)
    ]


def _run_goal_interactive(
    runtime: "AgentRuntime",
    objective: str,
    spec: Any,
    session=None,
) -> None:
    """交互模式下启动并跑完一个 goal，结束后恢复只读边界。"""
    goal = runtime.goal
    goal.reset(objective, spec)
    _set_goal_mode(runtime, True)
    try:
        directory = os.environ.get("OPENCLAW_CHECKPOINT_DIR", "").strip() or None
        run_goal(runtime.flow, goal, runtime=runtime, checkpoint_dir=directory)
    except (ValueError, OSError) as exc:
        goal.active = False
        goal.outcome = "blocked"
        goal.block_reason = str(exc)
        goal.file_changes_partial = True
        if runtime._journal is not None:
            runtime._journal.close()
        print(f"[Goal] 无法启动或恢复任务：{exc}")
    finally:
        _set_goal_mode(runtime, False)
        if session is not None:
            root = Path(spec.workspace_root).resolve()
            cwd = session.cwd or root
            session.changed_files = tuple(
                (root / name).relative_to(cwd).as_posix() if (root / name).is_relative_to(cwd)
                else (root / name).as_posix() for name in goal.changed_files
            )
            session.changed_files_partial = goal.file_changes_partial or goal.recovery_uncertain or goal.active
            record = {"objective": objective, "outcome": goal.outcome, "workspace": str(root),
                      "changed_files": goal.changed_files, "changed_files_partial": session.changed_files_partial}
            runtime.conv_mem.add_message({"role": "assistant", "content": "任务执行记录\n" + json.dumps(record, ensure_ascii=False)})


def _interactive_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM") != "dumb"


def _read_chat_input() -> str:
    if _interactive_terminal():
        from prompt_toolkit import prompt

        # Keep the entire paste in the editor until the user explicitly accepts it.
        return prompt("You: ", multiline=True, prompt_continuation="... ",
                      bottom_toolbar="Enter 换行 · Esc 再按 Enter 发送 · Ctrl+C 清空 · 空输入 Ctrl+D 退出")

    # Line-oriented input for pipes and terminals without cursor control.
    first = input("You: ")
    if first.strip() == "/paste":
        lines = []
        while True:
            line = input("... ")
            if line == "/end":
                return "\n".join(lines)
            lines.append(line)

    fenced = re.fullmatch(r"\s*```[\w.+#-]*\s*", first)
    python_block = re.fullmatch(r"\s*(?:async\s+def|def|class)\s+[^\n]+:\s*(?:#.*)?", first)
    if not (fenced or python_block):
        return first.strip()
    lines = [first]
    while True:
        try:
            line = input("... ")
        except EOFError:
            break
        if python_block and not line.strip():
            break
        lines.append(line)
        if fenced and line.strip() == "```":
            break
    return "\n".join(lines)


def run_chat() -> None:
    """运行对话循环。"""
    cwd = Path.cwd().resolve()
    # 工作区 = 当前目录最近的 git 仓库根；没有 .git 就是当前目录。
    # 原先固定成「脚本所在仓库」，于是用户 cd 到别的项目再运行时，
    # run_tests / git_commit / 记忆全都指向 OpenClaw 自己 —— 验证的是
    # 另一个仓库，比不验证更危险。评测侧本来就是 _build_agent(sandbox,
    # sandbox)，这里与它对齐。
    from agent.planning.decisions import Clarify, Goal as GoalDecision
    from agent.routing.structured_turn import StructuredSession, resolve_structured_turn
    from agent.planning.workspace import find_workspace
    from telemetry.decision_log import JsonlRecorder, build_event
    project_root = find_workspace(cwd)

    # ---- 初始化 agent 运行时（记忆/工具/Flow）----
    runtime = _build_agent(cwd, project_root)
    # ---- 循环防护：注入 metrics_collector，ToolCallNode 据此做分级响应 ----
    from evals.metrics import MetricsCollector
    runtime.context["metrics_collector"] = MetricsCollector()
    # 启动时没有 active goal → 普通对话是只读的。
    _set_goal_mode(runtime, False)
    conv_mem = runtime.conv_mem
    memory_manager = runtime.memory_manager
    goal = runtime.goal
    flow = runtime.flow
    # 跨轮澄清状态：只活在本次交互会话里。评测/单轮调用不传它，
    # 行为与之前一致。
    session = StructuredSession(cwd=project_root)
    # 决策日志：每次 Chat/Clarify/Goal 都留一条可回放的事件。
    # 写失败只会少一条日志，不影响对话（recorder 内部吞异常）。
    # 落到 OpenClaw 自己的安装目录，而不是被操作的仓库 ——
    # 用户的工作区不该因为一次对话多出 .openclaw/。
    state_dir = Path(__file__).resolve().parent.parent / ".openclaw"
    decision_recorder = JsonlRecorder(state_dir / "decisions.jsonl")
    cli_session_id = f"cli-{uuid.uuid4().hex[:12]}"

    print("=" * 60)
    print("[Agent with Goal]")
    print("=" * 60)
    print(f"[CWD] 工作目录: {cwd}")
    print(f"[Memory] 记忆条目: {len(memory_manager.list_topics())}")
    print("普通对话（只读）: read, bash(只读命令), grep, find, ls, search, run_tests, memory_*")
    print("可以直接描述任务，也可以用 /goal <目标>。需要确认时会先展示计划。")
    print("Goal 命令: /goal <goal>, /goal status, /goal clear")
    print("/compress — 手动压缩上下文（将早期消息压为摘要）")
    if not _interactive_terminal():
        print("多行输入请先单独输入 /paste，粘贴完成后单独输入 /end 发送。")
    print("输入 'quit' 或 'exit' 退出\n")

    while True:
        try:
            user_input = _read_chat_input()
        except KeyboardInterrupt:
            print("已取消本次输入。")
            continue
        except EOFError:
            user_input = "exit"

        command_text = user_input.strip()
        if command_text.lower() in ("quit", "exit", "q"):
            _finalize_session(conv_mem, memory_manager)
            # ---- Token 消耗统计 ----
            from core.llm_client import get_client
            token_summary = get_client().token_summary()
            if token_summary.strip():
                print(f"\n[Token] 消耗统计:{token_summary}")
            print("\n再见！")
            break

        if not command_text:
            continue

        if re.match(r"^/goal(?:\s|$)", command_text):
            command = command_text.removeprefix("/goal").strip()

            if not command or command == "status":
                if goal.text:
                    print(f"\n[Goal] Goal: {goal.text}\nActive: {goal.active}\n")
                else:
                    print("\n[Goal] No active goal. Use /goal <goal> to start one.\n")
                continue

            if command == "clear":
                goal.reset(None)
                session.clear(forget_task=True)
                _set_goal_mode(runtime, False)
                print("\n[Goal] Goal cleared.\n")
                continue

            session.clear()
            user_input = command
            command_text = command

        # /compress 命令：手动压缩上下文
        if command_text == "/compress":
            result = conv_mem.compress(force=True)
            print(f"\n[Compress] {result}\n")
            continue

        # 检测显式触发词（"记住"/"别忘了"等）
        trigger_hint = _detect_memory_triggers(user_input)
        if trigger_hint:
            conv_mem.add_message({"role": "system", "content": trigger_hint})

        # ---- 解析这句话该走哪条路 ----
        # 意图层只给证据（有代码/要修/要解释），这里出决定：
        #   Chat    → 普通只读对话
        #   Clarify → 先问一句，绝不动文件
        #   Goal    → 先打印计划，用户确认后才执行
        # 确认步骤不是形式主义：误开 goal 的代价是在错误的工作区里改文件，
        # 而多问一句的代价只有一行输出。
        started = time.perf_counter()
        interpretation, resolved = resolve_structured_turn(user_input, project_root, session)
        try:
            event = build_event(user_input, None, resolved, cwd=project_root, transport="cli",
                                session_id=cli_session_id, decision_id=resolved.decision_id,
                                latency_ms=(time.perf_counter() - started) * 1000)
            decision_recorder.record(replace(event, settled_by=interpretation.source,
                                             error=interpretation.reason))
        except Exception:
            pass

        if isinstance(resolved, Clarify):
            print(f"\n{resolved.render()}\n")
            # 把「问」和「答」都写进历史，下一轮用户回答时上下文是连贯的。
            # 这里没有调用 LLM，但 assistant 消息就是系统实际说出口的话。
            conv_mem.add_message({"role": "user", "content": user_input})
            conv_mem.add_message(
                {"role": "assistant", "content": resolved.question})
            continue

        if isinstance(resolved, Chat) and resolved.reason == "last_task_changes":
            print(resolved.hint)
            conv_mem.add_message({"role": "user", "content": user_input})
            conv_mem.add_message({"role": "assistant", "content": resolved.hint})
            continue

        if isinstance(resolved, GoalDecision):
            print(f"\n[Goal] {resolved.spec.proposal()}")
            if not resolved.requires_confirmation:
                session.clear()
                _run_goal_interactive(runtime, resolved.spec.objective, resolved.spec, session)
                continue
            # R3 = 敏感文件 / 破坏性操作 / 越界路径。这类操作即使解析置信度
            # 很高也要**显式打字确认**，防止一个回车就把 .env 或历史改掉。
            if resolved.risk_tier == "R3":
                prompt = (
                    "[!] 高风险操作（敏感文件/破坏性/越界路径），"
                    "请输入 yes 确认执行 (yes/N): "
                )
                accepted = ("yes",)
            else:
                prompt = "现在开始执行？(y/N): "
                accepted = ("y", "yes", "是", "好", "开始")
            try:
                answer = input(prompt).strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = ""
            if answer in accepted:
                session.clear()
                _run_goal_interactive(runtime, resolved.spec.objective, resolved.spec, session)
                continue
            # 用户拒绝自动执行 → 本轮降级为只读对话，不改任何文件。
            session.clear()
            conv_mem.add_message({
                "role": "system",
                "content": (
                    "[系统] 用户拒绝了自动执行上面的计划。"
                    "本轮只做只读分析或回答，不要修改任何文件。"
                ),
            })

        # 检测输入信号（有代码吗/要干什么/是不是在提问），位置与上面的
        # 记忆触发词一致：**在用户消息之前**注入一条 system，
        # 让模型读到指令时紧接着就看到真正的内容。
        intent_hint = getattr(resolved, "hint", "")
        reading = interpretation.reading
        if isinstance(resolved, Chat) and reading and reading.expression.value == "material":
            from intent.signals import detect
            if (signals := detect(user_input)).code_only:
                resolved = replace(resolved, reason="snippet_review", hint=signals.hint())
                intent_hint = resolved.hint
        snippet_reply = isinstance(resolved, Chat) and resolved.snippet_reply
        if intent_hint and not snippet_reply:
            conv_mem.add_message({"role": "system", "content": intent_hint})

        conv_mem.add_message({"role": "user", "content": user_input})
        flow.run(resolved if snippet_reply else None)


def main() -> None:
    from core.llm_config import get_config

    cfg = get_config()
    p = cfg.get_provider()
    if not p.api_key:
        print("[Warning] 提示：请先配置 LLM 供应商")
        print("   方式1（推荐）: 编辑项目根目录的 config.yaml，设置 api_key_env 对应的环境变量")
        print("   方式2（旧）  : 设置环境变量 OPENAI_API_KEY 和 OPENAI_BASE_URL")
        return

    run_chat()
