"""Execute the build selected by trusted task configuration."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import tempfile

from tools.builtins.tool_def import PARALLEL_EXCLUSIVE, Tool, ToolOutput
from tools.executor import MAX_CALL_TIMEOUT
from tools.verification.verification_cache import fingerprint


@dataclass(frozen=True)
class ProjectBuild:
    argv: tuple[str, ...]
    cwd: str
    timeout: int

    def __post_init__(self):
        if (not isinstance(self.argv, tuple) or not self.argv
                or any(not isinstance(arg, str) or "\0" in arg for arg in self.argv)
                or not Path(self.argv[0]).is_absolute()):
            raise ValueError("Build argv requires an absolute executable and literal arguments.")
        if not isinstance(self.cwd, str) or not self.cwd or Path(self.cwd).is_absolute():
            raise ValueError("Build cwd must be relative to the task workspace.")
        if type(self.timeout) is not int or not 1 <= self.timeout <= MAX_CALL_TIMEOUT:
            raise ValueError("Build timeout exceeds the executor's supported range.")


def make_run_project_command_tool(build: ProjectBuild, goal, ledger, *, root: Path, env, exclusions,
                                  execution_build=None):
    from agent.contracts import can_run_project_build

    root = root.resolve()
    env = dict(env)

    def run_project_command(operation: str):
        if operation != "build":
            raise ValueError("Operation is not registered. Available operation: build.")
        if not can_run_project_build(goal) or Path(goal.spec.workspace_root).resolve() != root:
            raise ValueError("Build is allowed during verification of the configured project task.")
        cwd = (root / build.cwd).resolve()
        if not cwd.is_relative_to(root) or not cwd.is_dir():
            raise ValueError("The configured build directory must exist inside the workspace.")

        ledger.project_build_evidence = None
        exclude = exclusions()
        revision = ledger.revision
        before = fingerprint(root, bounded=False, exclude=exclude)
        if before is None:
            raise ValueError("Could not fingerprint the workspace for this build.")
        with tempfile.TemporaryFile(mode="w+b") as output:
            command = execution_build() if execution_build else build
            try:
                completed = subprocess.run(
                    command.argv, cwd=cwd, env=env, shell=False, stdout=output,
                    stderr=subprocess.STDOUT, timeout=command.timeout,
                )
            except subprocess.TimeoutExpired:
                return ToolOutput("Build timed out. Inspect the workspace before retrying.",
                                  {"build_ok": False, "error_kind": "timeout", "side_effect_unknown": True})
            output.seek(max(0, output.tell() - 8000))
            tail = output.read().decode("utf-8", errors="replace")

        stable = ledger.revision == revision and fingerprint(root, bounded=False, exclude=exclude) == before
        passed = completed.returncode == 0 and stable
        if passed:
            ledger.project_build_evidence = (str(goal.generation), revision, before)
        status = f"Build exit code {completed.returncode}."
        if not stable:
            ledger._mark_dirty()
            status += " Workspace inputs changed during the build."
        return ToolOutput(f"{status}\n{tail}", {"build_ok": passed, "exit_code": completed.returncode})

    return Tool(
        "run_project_command",
        "Run the registered project build during verification. Supply operation='build'.",
        {"type": "object", "properties": {"operation": {"type": "string", "enum": ["build"]}},
         "required": ["operation"], "additionalProperties": False},
        run_project_command, parallelism=PARALLEL_EXCLUSIVE, timeout=build.timeout,
    )
