"""Authorize tool dispatch against the current task and execution stage."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import shlex
from typing import Any

from agent.planning.task_plan import requires_changed_artifact
from agent.runtime.plan_progress import PlanProgress
from agent.safety.access_scope import AccessScope
from agent.safety.task_scope import scope_for
from agent.verification.completion_gate import requires_project_build

REPOSITORY_EVAL_SOURCES = frozenset({"repository-pilot", "repository-pilot-candidate"})


def tool_guard(spec: Any, progress: PlanProgress | None, call: Any) -> str | None:
    """Fail closed for unknown tools and opaque shell commands under a contract."""
    task = progress.current if progress else None
    scope = scope_for(spec, task, progress)
    if progress is not None and task is None:
        scope = replace(scope, write=())
    name, args = call.name, call.arguments
    from agent.runtime.script_runtime import requires_runtime
    script_runtime = requires_runtime(spec)
    if name == "run_project":
        if not script_runtime or args or (task is not None and task.workflow not in ("discovery", "verification")):
            return "[scope] run_project requires a registered script profile and discovery/final verification; no arguments."
        return None
    if script_runtime and name in ("bash", "scratch_check", "run_project_command"):
        return "[scope] Script repair executes code only through the registered Docker runtime."
    if script_runtime and name == "run_tests" and (spec.acceptance != "tests" or args.get("paths") or (task is not None and task.workflow != "verification")):
        return "[scope] Script repair permits only the registered full pytest check after repair submission, when tests are required."
    if getattr(spec, "commit_policy", "default") == "manual" and name == "git_commit":
        return "[scope] Git commit requires separate user approval for this goal."
    if task and task.workflow == "discovery" and name not in (
            "find", "glob", "grep", "ls", "read", "complete_task", "ask_user", "goal_complete"):
        return "[scope] Read-only discovery. Inspect source, then register exact write_paths using complete_task."
    try:
        cwd = scope.resolve(str(args.get("cwd") or scope.root))
        if name in ("write", "edit", "read", "ls", "grep", "find", "glob"):
            path = scope.resolve(str(args.get("path") or "."), cwd)
            writing = name in ("write", "edit")
            if writing and task and task.workflow == "test_generation" and progress:
                from agent.planning.discovery_binding import subject_binding_rejection
                if rejection := subject_binding_rejection(progress, progress.index, spec.workspace_root):
                    return f"[scope] {rejection}"
            if writing and scope.file_policy is not None and not scope.file_policy.allows_write(path.relative_to(scope.root)):
                message = ("[scope] public file policy rejects this path. Keep protected files unchanged; "
                           "write requested test_*.py files within the current write scope.")
                if getattr(spec, "source", "") in REPOSITORY_EVAL_SOURCES:
                    return message + " Allowed write roots: " + ", ".join(spec.write_scope)
                return message + " Use scratch_check for temporary checks; its files are cleaned automatically."
            if not scope.permits(path, write=writing):
                return "[scope] path is outside the current task's permitted " + ("write" if writing else "read") + " scope"
            # Tools without cwd run from the process directory; pin it to this contract.
            args["cwd"] = str(cwd)
            args["path"] = str(path)
            return None
        if name == "bash":
            return _bash_guard(scope, args, cwd)
        if name == "run_tests":
            if spec.acceptance == "none":
                return "[scope] test execution was explicitly disabled for this goal"
            # Project tests are executable code, not a sandboxed read operation.
            # Limit paths to literal workspace entries, not pytest option injection.
            from tools.verification.run_tests import _parse_paths, _test_target_path
            targets = _parse_paths(args.get("paths", ""))
            if spec.acceptance == "buggy_regression":
                if not targets or progress is None:
                    return "[scope] Run the newly written regression test files explicitly."
                for raw in targets:
                    path = scope.resolve(_test_target_path(raw))
                    relative = path.relative_to(scope.root)
                    if ("::" in raw or not spec.file_policy.allows_write(relative) or not path.is_file()
                            or str(relative) not in progress.artifact_baselines):
                        return "[scope] Select whole generated test files in this task's write scope."
            for raw in targets:
                if not scope.permits(scope.resolve(_test_target_path(raw)), write=False):
                    return "[scope] invalid test target"
            return None
        if name == "run_project_command":
            if not requires_project_build(spec):
                return "[scope] This task does not require a registered build."
            if progress is None:
                return "[scope] The registered build requires an active task plan."
            if progress.index < len(progress.plan.tasks) - 1:
                message = (f"[scope] Build is locked at step_id={progress.index} ({task.workflow}). "
                           f"It becomes available at verification step_id={len(progress.plan.tasks) - 1}. ")
                if task.mutating:
                    action = "Make any outstanding changes with edit or write. " if requires_changed_artifact(task) else ""
                    return (message + action
                            + f"Record the work with complete_task(step_id={progress.index}, "
                              "artifacts=[<actual repository-relative file paths>]). "
                              "Once the plan reaches final verification, run the build and full test suite.")
                return (message + f"Finish the current step and record it with "
                        f"complete_task(step_id={progress.index}) before retrying the build.")
            if args != {"operation": "build"}:
                return "[scope] Only the registered build operation is available. Supply operation='build'."
            return None
        if name == "calculate":
            return None
        if name == "scratch_check":
            if getattr(spec, "source", "") in REPOSITORY_EVAL_SOURCES:
                return "[scope] Temporary Python checks are disabled for repository evaluation."
            if spec.acceptance == "none":
                return "[scope] checks were disabled for this goal"
            return None
        if name in ("goal_complete", "complete_task", "ask_user", "memory_read", "memory_search", "memory_list"):
            return None
        return "[scope] tool is not authorized by this task contract"
    except (ValueError, TypeError, OSError) as exc:
        return f"[scope] invalid tool arguments: {exc}"


def _bash_guard(scope: AccessScope, args: dict, cwd: Path) -> str | None:
    command = str(args.get("command", ""))
    # Arbitrary shell programs can write outside any lexical path check.
    # Contracted tasks use file tools to edit and run_tests to execute tests.
    if any(c in command for c in ";&|><`$\n\r"):
        return "[scope] shell composition is disabled; use file tools and run_tests"
    words = shlex.split(command, posix=True)
    if not words:
        return "[scope] empty shell command"
    if words[:2] in (["git", "status"], ["git", "diff"], ["git", "log"], ["git", "show"]):
        import os
        from tools.git_boundary import verify_git_root
        if any(k.startswith("GIT_") and k not in ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL") for k in os.environ):
            return "[scope] Git environment overrides are not authorized"
        verify_git_root(scope.root)
        if any(w.startswith("-") and w not in ("--stat", "--short", "--oneline", "--name-only", "--no-pager")
               for w in words[2:]):
            return "[scope] unsupported git option"
        # Some git options execute programs; prohibit options beyond this small set.
    elif words in (["pwd"], ["python", "--version"]):
        pass
    else:
        return "[scope] opaque shell commands are disabled; use read/grep/ls, write/edit and run_tests"
    args["cwd"] = str(cwd)
    return None
