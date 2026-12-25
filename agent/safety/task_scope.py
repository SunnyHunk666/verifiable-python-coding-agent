"""Resolve read and write scopes for a task and its active plan step."""
from __future__ import annotations

from pathlib import Path, PureWindowsPath
from typing import Any

from agent.planning.creation_scope import validate_creation_paths
from agent.runtime.plan_progress import PlanProgress
from agent.safety.access_scope import AccessScope, is_test_path
from intent.taxonomy import IntentTask


def _located_path(spec, task, raw):
    """Validate an exact Python artifact at registration and again at dispatch."""
    from agent.safety.policy import classify_risk, RISK_R3
    if not isinstance(raw, str) or not raw or PureWindowsPath(raw).anchor or any(c in raw for c in "\\:*?\x00"):
        raise ValueError("Use a literal workspace-relative path with forward slashes.")
    relative = Path(raw)
    if (relative.as_posix() != raw or any(part.startswith(".") or part.casefold() in ("_scratch", "__pycache__", "memory")
                                          or part.rstrip(" .") != part or PureWindowsPath(part).is_reserved()
                                          for part in relative.parts)):
        raise ValueError("Hidden, parent and runtime paths cannot be registered.")
    root = spec.workspace_root
    path = root / relative
    if (path.resolve() != path or not path.resolve().is_relative_to(root) or path.is_dir()
            or path.exists() and (not path.is_file() or path.stat().st_nlink > 1)
            or path.suffix != ".py" or path.name in ("conftest.py", "setup.py")
            or any(path == root / name for name in (*spec.protected_files, *spec.write_scope))):
        raise ValueError("Path is protected, already assigned, or not a regular Python artifact.")
    if classify_risk(task.action, cwd=root, workspace=root, scope=(raw,), text="", has_tests=True) == RISK_R3:
        raise ValueError("A sensitive target requires an explicit request.")
    if task.workflow == "test_generation":
        if (not (path.name.startswith("test_") or path.name.endswith("_test.py"))
                or (relative.parent != Path(".") and not {"test", "tests"}.intersection(relative.parts[:-1]))):
            raise ValueError("Choose a new Python test file.")
    elif task.operation == "create" and task.workflow == "feature":
        if is_test_path(path, root) or not path.parent.is_dir():
            raise ValueError("Select a new Python module in an existing implementation directory.")
        if task.creation_scope and task.creation_scope.directory and relative.parent.as_posix() != task.creation_scope.directory:
            raise ValueError(f"New module must be directly inside the user-specified directory {task.creation_scope.directory}.")
    elif task.operation != "modify" or not path.is_file() or is_test_path(path, root):
        raise ValueError("Choose an existing Python implementation file for this repair.")
    return path


def scope_for(spec: Any, task: IntentTask | None = None, progress: PlanProgress | None = None) -> AccessScope:
    policy = getattr(spec, "file_policy", None)
    tests_only = task is not None and task.workflow == "test_generation"
    writes = spec.write_scope
    if tests_only and getattr(policy, "test_roots", ()):
        writes = policy.test_roots
        tests_only = False  # The repository policy enforces its own test filenames.
    if task is not None and not task.mutating:
        writes = ()
    elif task is not None and getattr(spec, "source", "") == "web_structured":
        # The structured router binds each mutation to one exact file.
        writes = (task.target_file,) if task.target_file in spec.write_scope else ()
        if (not task.target_file and progress and progress.index and task is progress.current
                and progress.plan.tasks[progress.index - 1].workflow == "discovery"):
            receipt = progress.receipts.get(str(progress.index - 1), {})
            from agent.planning.stage_scope import validate_stage_scope_receipt
            try:
                validate_stage_scope_receipt(progress, progress.index-1, receipt)
                candidates = receipt.get("write_paths", [])
                validate_creation_paths(task, candidates)
            except (ValueError, TypeError, KeyError):
                candidates = []  # A raw path list cannot restore a staged grant.
            valid = []
            for raw in candidates:
                try:
                    path = _located_path(spec, task, raw)
                    relative = str(path.relative_to(spec.workspace_root))
                    if (task.operation == "create" and path.exists() and not (
                            relative in progress.artifact_baselines and progress.artifact_baselines[relative] is None)):
                        continue
                    valid.append(raw)
                except (ValueError, RuntimeError, OSError):
                    continue
            writes = tuple(valid)
    return AccessScope(spec.workspace_root, spec.read_scope, writes, tests_only, policy,
                       exact_write_files=getattr(spec, "source", "") == "web_structured")
