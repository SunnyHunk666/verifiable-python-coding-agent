"""Compatibility imports and startup entry point for the Agent CLI."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent.cli import (
    _read_chat_input as _read_chat_input,
    _run_goal_interactive as _run_goal_interactive,
    _set_goal_mode as _set_goal_mode,
    main as main,
    run_chat as run_chat,
)
from agent.runtime.agent_runtime import AgentRuntime as AgentRuntime
from agent.runtime.automatic_closeout import (
    _finish_verified_goal as _finish_verified_goal,
    _review_test_conflict as _review_test_conflict,
)
from agent.runtime.builder import _build_agent as _build_agent
from agent.runtime.chat_node import ChatNode as ChatNode
from agent.runtime.goal_completion import make_goal_complete_tool as make_goal_complete_tool
from agent.runtime.goal_messages import (
    _current_requirements as _current_requirements,
    goal_message as goal_message,
)
from agent.runtime.goal_runner import run_goal as run_goal
from agent.runtime.goal_state import GoalState as GoalState
from agent.runtime.tool_call_node import ToolCallNode as ToolCallNode
from tools.verification.run_tests import GATE_REJECTION_MARKER as GATE_REJECTION_MARKER


if __name__ == "__main__":
    main()
