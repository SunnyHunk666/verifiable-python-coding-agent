"""Compatibility exports for callers of the former goal resolver."""

# Keep these exports available to callers using the original resolver module.
from agent.planning.decisions import (
    ACCEPT_EVIDENCE as ACCEPT_EVIDENCE,
    ACCEPT_NONE as ACCEPT_NONE,
    ACCEPT_REPRO as ACCEPT_REPRO,
    ACCEPT_TESTS as ACCEPT_TESTS,
    Chat as Chat,
    Clarify as Clarify,
    Goal as Goal,
    GoalSpec as GoalSpec,
    Resolution as Resolution,
)
from agent.planning.acceptance import _acceptance_for as _acceptance_for
from agent.planning.interpretation_router import _CONDITIONAL_WORK as _CONDITIONAL_WORK
from agent.planning.targets import (
    _EDIT_REFERENCE as _EDIT_REFERENCE,
    _extract_paths as _extract_paths,
    _has_action_target as _has_action_target,
    _has_code_suffix as _has_code_suffix,
)
from agent.routing.turn_commands import (
    _CANCEL as _CANCEL,
    _EDIT_LAST_CHANGE as _EDIT_LAST_CHANGE,
    _LIST_CHANGES as _LIST_CHANGES,
    _READ_LAST_CHANGE as _READ_LAST_CHANGE,
)
from agent.planning.workspace import find_workspace as find_workspace, has_test_infra as has_test_infra
