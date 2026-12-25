"""Track serial plan progress, receipts, and per-task artifact baselines."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path, PureWindowsPath
import re

from agent.planning.creation_scope import validate_created_delivery, validate_creation_paths
from intent.taxonomy import IntentTask, TaskPlan


@dataclass
class PlanProgress:
    """Ordered task cursor with recovery from a failed verification step."""
    plan: TaskPlan
    completed: list[int] = field(default_factory=list)
    receipts: dict[str, dict] = field(default_factory=dict)
    artifact_baselines: dict[str, str | None] = field(default_factory=dict)
    behavior_baseline: dict | None = None
    test_function_baselines: dict[str, dict | None] = field(default_factory=dict)
    reopened_test_paths: dict[str, dict[str, str]] = field(default_factory=dict)
    implementation_baselines: dict[str, dict] = field(default_factory=dict)
    runtime_baseline: dict | None = None
    # Transient observations. Resuming an unfinished discovery requires a fresh read.
    discovery_reads: set[str] = field(default_factory=set, repr=False)
    discovery_dirs: set[str] = field(default_factory=set, repr=False)
    discovery_read_digests: dict[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        from agent.runtime.script_runtime import validate_runtime_baseline
        validate_runtime_baseline(self.runtime_baseline)
        if (any(type(i) is not int for i in self.completed)
                or self.completed != list(range(len(self.completed)))
                or len(self.completed) > len(self.plan.tasks)):
            raise ValueError("invalid plan cursor")
        if not isinstance(self.receipts, dict) or any(str(i) not in {str(n) for n in self.completed} or not isinstance(v, dict) for i, v in self.receipts.items()):
            raise ValueError("invalid step receipts")
        if not isinstance(self.artifact_baselines, dict) or any(
            not isinstance(path, str) or not path or Path(path).is_absolute() or ".." in Path(path).parts
            or (digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)))
            for path, digest in self.artifact_baselines.items()
        ):
            raise ValueError("invalid artifact baselines")
        from agent.verification.structured_pairs import validate_baselines
        validate_baselines(self.plan, self.implementation_baselines, self.receipts, self.artifact_baselines)
        baseline = self.behavior_baseline
        if not isinstance(self.test_function_baselines, dict) or any(
                not isinstance(key, str) or (value is not None and (not isinstance(value, dict)
                or any(not isinstance(n, str) or not isinstance(d, str) or not re.fullmatch(r"[0-9a-f]{64}", d)
                       for n, d in value.items())))
                for key, value in self.test_function_baselines.items()):
            raise ValueError("invalid test function baselines")
        if not isinstance(self.reopened_test_paths, dict) or any(
                key not in {str(i) for i, t in enumerate(self.plan.tasks[:-1]) if t.workflow == "discovery"
                            and self.plan.tasks[i + 1].test_subjects is not None}
                or not isinstance(paths, dict) or any(not isinstance(n, str) or not n
                    or PureWindowsPath(n).anchor or ".." in Path(n).parts or not isinstance(d, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", d) for n, d in paths.items())
                for key, paths in self.reopened_test_paths.items()):
            raise ValueError("invalid reopened test paths")
        if baseline is not None and (not isinstance(baseline, dict)
                                     or not isinstance(baseline.get("files"), list)
                                     or not all(isinstance(p, str) for p in baseline["files"])
                                     or not isinstance(baseline.get("witnesses"), dict)
                                     or not all(isinstance(rows, list) for rows in baseline["witnesses"].values())):
            raise ValueError("invalid public behavior baseline")

    @classmethod
    def from_dict(cls, plan: TaskPlan, state: dict) -> PlanProgress:
        progress = cls(plan, state["completed"], state.get("receipts", {}), state.get("artifact_baselines", {}),
                       state.get("behavior_baseline"), state.get("test_function_baselines", {}),
                       state.get("reopened_test_paths", {}), state.get("implementation_baselines", {}),
                       state.get("runtime_baseline"))
        progress.completed = list(progress.completed)
        progress.receipts = dict(progress.receipts)
        for index in progress.completed:
            receipt = progress.receipts.get(str(index), {})
            if "test_nodes" in receipt:
                nodes = receipt["test_nodes"]
                if (plan.tasks[index].test_subjects is None or not isinstance(nodes, dict) or not nodes
                        or set(nodes) != {Path(n).as_posix() for n in receipt.get("changed_artifacts", [])}
                        or any(not isinstance(names, list) or not names
                               or any(not isinstance(n, str) or not n for n in names)
                               for names in nodes.values())):
                    raise ValueError("invalid test delivery receipt")
            if plan.tasks[index].workflow == "discovery":
                receipt = progress.receipts.get(str(index), {})
                paths, inspected = receipt.get("write_paths"), receipt.get("inspected")
                directories = receipt.get("inspected_dirs", [])
                if (receipt.get("workflow") != "discovery" or receipt.get("step_id") != index
                        or not isinstance(paths, list) or not paths or not isinstance(inspected, list)
                        or not isinstance(directories, list) or index + 1 >= len(plan.tasks)
                        or not all(isinstance(name, str) and name for name in (*paths, *inspected, *directories))):
                    raise ValueError("invalid discovery receipt")
                following = plan.tasks[index + 1]
                validate_creation_paths(following, paths)
                if (following.workflow == "test_generation" and not inspected
                        or following.operation == "modify" and not set(paths) <= set(inspected)
                        or following.workflow == "feature" and following.operation == "create"
                        and any(Path(p).parent.as_posix() not in directories for p in paths)):
                    raise ValueError("invalid discovery receipt")
                from agent.planning.discovery_binding import validate_subject_receipt
                validate_subject_receipt(progress, index, receipt)
                from agent.planning.stage_scope import validate_stage_scope_receipt
                validate_stage_scope_receipt(progress, index, receipt)
            if plan.tasks[index].creation_scope is not None and plan.tasks[index].creation_scope.file_count is not None:
                validate_created_delivery(progress, index, progress.receipts.get(str(index), {}).get("changed_artifacts", []))
        progress.artifact_baselines = dict(progress.artifact_baselines)
        return progress

    @property
    def index(self) -> int:
        return len(self.completed)

    @property
    def current(self) -> IntentTask | None:
        return self.plan.tasks[self.index] if self.index < len(self.plan.tasks) else None

    def advance(self) -> None:
        if self.current is None:
            raise ValueError("plan already completed")
        if not set(self.current.depends_on).issubset(self.completed):
            raise ValueError("task dependencies are incomplete")
        self.completed.append(self.index)

    def reopen_for_failed_verification(self) -> int | None:
        tasks = self.plan.tasks
        verification = self.index if self.current is not None else self.index - 1
        if verification < 0 or tasks[verification].workflow != "verification":
            return None
        reopen = None
        for index in range(verification - 1, -1, -1):
            if tasks[index].workflow == "verification":
                break
            if tasks[index].mutating:
                reopen = index
        if reopen is None:
            return None
        return self.reopen_from(reopen)

    def reopen_from(self, reopen: int) -> int | None:
        if not 0 <= reopen < self.index:
            return None
        # A serial rewind may invalidate a later discovery whose new test
        # artifact now exists. Preserve only its exact previously submitted
        # digest so that a later re-registration can distinguish our file from
        # a pre-existing or externally replaced one.
        for index in self.completed[reopen:]:
            if (self.plan.tasks[index].workflow == "discovery" and index + 1 < self.index
                    and self.plan.tasks[index + 1].test_subjects is not None):
                discovery = self.receipts.get(str(index), {})
                submitted = self.receipts.get(str(index + 1), {}).get("artifacts", {})
                registered = set(discovery.get("write_paths", []))
                paths = {Path(n).as_posix(): d for n, d in submitted.items()
                         if Path(n).as_posix() in registered and n in self.artifact_baselines
                         and self.artifact_baselines[n] is None}
                if paths:
                    self.reopened_test_paths[str(index)] = paths
        for index in self.completed[reopen:]:
            self.receipts.pop(str(index), None)
        del self.completed[reopen:]
        self.discovery_reads.clear()
        self.discovery_dirs.clear()
        self.discovery_read_digests.clear()
        return reopen

    def to_dict(self, *, include_snapshot_content: bool = True) -> dict:
        return {"completed": list(self.completed), "receipts": self.receipts,
                "artifact_baselines": dict(self.artifact_baselines),
                **({"behavior_baseline": self.behavior_baseline} if self.behavior_baseline is not None else {}),
                **({"test_function_baselines": self.test_function_baselines} if self.test_function_baselines else {}),
                **({"reopened_test_paths": self.reopened_test_paths} if self.reopened_test_paths else {}),
                **({"runtime_baseline": self.runtime_baseline} if self.runtime_baseline is not None else {}),
                **(({"implementation_baselines": self.implementation_baselines} if include_snapshot_content else
                     {"implementation_baseline_digests": {step: {name: entry["sha256"] if entry else None
                                                               for name, entry in files.items()}
                                                          for step, files in self.implementation_baselines.items()}})
                   if self.implementation_baselines else {})}

    def remember_artifact(self, root: Path, path: Path, *, capture_implementation=False) -> None:
        if capture_implementation:
            from agent.verification.structured_pairs import remember_implementation
            remember_implementation(self, root, path)
        name = str(path.relative_to(root))
        if name not in self.artifact_baselines:
            self.artifact_baselines[name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        if self.current and self.current.test_subjects is not None:
            from agent.verification.test_delivery import baseline_key, inventory_test_functions
            key = baseline_key(self.index, name)
            if key not in self.test_function_baselines:
                self.test_function_baselines[key] = inventory_test_functions(path)

    def changed_artifacts(self, digests: dict[str, str]) -> list[str]:
        previous = {name: digest for receipt in self.receipts.values()
                    for name, digest in receipt.get("artifacts", {}).items()}
        return [name for name, digest in digests.items()
                if name in self.artifact_baselines and digest != self.artifact_baselines[name]
                and digest != previous.get(name)]
