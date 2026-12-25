"""Public-only configuration for the paired script diagnostic experiment.

This module contains no cases, reference implementations or grading oracles.
"""
from dataclasses import replace

from agent.goal_resolver import Goal
from tools.execution.script_sandbox import ProjectRuntimeProfile


def comparison_decision(data, workspace):
    from web.server import WebSession, resolve_structured_turn
    config = data["script_comparison"]
    if config.get("arm") not in ("static", "sandbox"):
        raise ValueError("Unknown script comparison arm")
    raw = dict(config["profile"])
    raw["arguments"] = tuple(raw.get("arguments", []))
    profile = ProjectRuntimeProfile(**raw)
    reading, decision = resolve_structured_turn(data["goal"], workspace, WebSession(), runtime_profile=profile)
    if not isinstance(decision, Goal) or decision.spec.acceptance != "tests":
        raise ValueError("Comparison requires the same public pytest acceptance in both arms")
    protected = tuple(config["protected_files"])
    spec = replace(decision.spec, protected_files=protected)
    if config["arm"] == "static":
        spec = replace(spec, runtime_profile=None)
        decision = replace(decision, spec=spec, reason="script_comparison_static_control")
    else:
        decision = replace(decision, spec=spec)
    return reading, decision, profile


def configure_control(runtime, profile):
    """Static control has identical container pytest, but no startup tool/gate."""
    from agent.runtime.script_runtime import script_test_runner
    from tools.verification.verification_cache import runtime_excludes
    ctx = runtime.context
    ctx["public_validation_runner"] = script_test_runner(runtime.goal,
        lambda: runtime_excludes(ctx, runtime.memory_manager), None, [], profile_override=profile)
    original = runtime.executor.mutation_guard

    def guard(call):
        if call.name in ("run_project", "bash", "scratch_check", "run_project_command"):
            return "[scope] Static comparison allows source tools and registered container pytest, not host execution."
        if call.name == "run_tests" and call.arguments.get("paths"):
            return "[scope] Use the same registered full pytest suite in both experiment arms."
        return original(call)

    runtime.executor.mutation_guard = guard
    runtime.executor.tools = [t for t in runtime.executor.tools if t.name != "run_project"]
    runtime.executor.tool_map.pop("run_project", None)
    ctx["tools"] = [t for t in ctx["tools"] if t["function"]["name"] != "run_project"]
