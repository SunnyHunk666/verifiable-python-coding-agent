"""Compatibility exports for task contracts and execution helpers."""

from agent.persistence.contract_identity import (
    CONTRACT_VERSION as CONTRACT_VERSION,
    contract_dict as contract_dict,
    contract_id as contract_id,
)
from agent.planning.creation_scope import (
    creation_scope_hint as creation_scope_hint,
    validate_created_delivery as validate_created_delivery,
    validate_creation_paths as validate_creation_paths,
)
from agent.planning.task_plan import (
    build_plan as build_plan,
    plan_with_verification as plan_with_verification,
    requested_tasks as requested_tasks,
    requires_changed_artifact as requires_changed_artifact,
)
from agent.runtime.plan_progress import PlanProgress as PlanProgress
from agent.runtime.step_completion import make_complete_task_tool as make_complete_task_tool
from agent.safety.access_scope import AccessScope as AccessScope, is_test_path as is_test_path
from agent.safety.task_scope import _located_path, scope_for as scope_for
from agent.safety.tool_guard import (
    REPOSITORY_EVAL_SOURCES as REPOSITORY_EVAL_SOURCES,
    tool_guard as tool_guard,
)
from agent.verification.completion_gate import (
    _has_current_verification,
    _regression_rejection,
    can_auto_complete as can_auto_complete,
    can_run_project_build as can_run_project_build,
    completion_rejection as completion_rejection,
    has_current_full_verification as has_current_full_verification,
    has_current_project_build as has_current_project_build,
    paired_test_rejection as paired_test_rejection,
    public_reproduction_profile as public_reproduction_profile,
    reproduction_rejection as reproduction_rejection,
    requires_checked_submission as requires_checked_submission,
    requires_paired_tests as requires_paired_tests,
    requires_project_build as requires_project_build,
    verification_rejection as verification_rejection,
)
