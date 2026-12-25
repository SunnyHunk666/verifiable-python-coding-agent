"""Validate registered destinations and submitted artifacts for creation steps."""

from pathlib import PurePosixPath

def validate_creation_paths(task, paths):
    """The user's cardinality and directory constrain discovery, not its filename."""
    limit = task.creation_scope
    if limit is None:
        return
    if not isinstance(paths, (list, tuple)) or not paths or any(not isinstance(p, str) for p in paths):
        raise ValueError("Creation requires exact workspace-relative Python paths.")
    if len(paths) != len(set(paths)) or limit.file_count is not None and len(paths) != limit.file_count:
        raise ValueError(f"Register exactly {limit.file_count} distinct new implementation file(s) for this creation step." if limit.file_count is not None else "Register distinct new file paths.")
    from agent.planning.discovery_binding import implementation_name
    for path in paths:
        if implementation_name(path) != path:
            raise ValueError("Creation requires canonical implementation file paths.")
        if limit.directory and PurePosixPath(path).parent.as_posix() != limit.directory:
            raise ValueError(f"Register new module(s) directly inside {limit.directory}, not another directory.")


def validate_created_delivery(progress, step, changed):
    """An explicit artifact count cannot be satisfied by a partial submission."""
    from agent.planning.discovery_binding import relative_name
    task = progress.plan.tasks[step]
    if task.creation_scope is None or task.creation_scope.file_count is None:
        return
    registered = progress.receipts.get(str(step-1), {}).get("write_paths", [])
    validate_creation_paths(task, registered)
    names = [relative_name(p) for p in changed] if isinstance(changed,list) else []
    if len(names) != len(registered) or set(names) != set(registered):
        raise ValueError("Submit all and only the registered new module artifacts for this creation step.")


def creation_scope_hint(task):
    scope = task.creation_scope
    if scope is None:
        return ""
    count = f"Create exactly {scope.file_count} new implementation file(s). " if scope.file_count is not None else ""
    directory = f"The user specified directory {scope.directory}; inspect that directory with ls and register files directly inside it. " if scope.directory else ""
    return count + directory + "The module's member functions are requirements of its deliverable, not separate file destinations."
