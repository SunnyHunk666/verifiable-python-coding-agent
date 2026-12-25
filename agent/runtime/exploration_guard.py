"""Use in-scope file reads and targeted grep matches to detect exploration stalls."""

from dataclasses import dataclass, field

from agent.safety.task_scope import scope_for


EXPLORATION_NUDGE_NOTE = "exploration_nudge"
EXPLORATION_TOOLS = frozenset({
    "read", "grep", "find", "ls", "glob", "memory_read", "memory_search", "memory_list",
})
ROUNDS_WITHOUT_NEW_FILE = 3
TEST_ROUNDS_WITHOUT_EVIDENCE = 4


@dataclass
class ExplorationGuard:
    step: int | None = None
    candidates: dict[str, None] = field(default_factory=dict)
    rounds_without_progress: int = 0
    nudged: bool = False
    edited: bool = False
    test_evidence: dict[str, str] = field(default_factory=dict)
    inspected_results: set[tuple[str, int]] = field(default_factory=set)

    def observe(self, goal, previous_step, calls, results) -> str | None:
        progress = goal.progress
        if (not goal.active or progress is None or progress.current is None or not progress.current.mutating
                or progress.current.workflow not in ("bugfix", "feature", "test_generation")):
            self._reset(None)
            return None
        if self.step != progress.index or previous_step != progress.index:
            self._reset(progress.index)
        if previous_step != progress.index or self.nudged or self.edited:
            return None

        if any(call.name in ("edit", "write") and not result.is_error
               and not result.content.startswith("No changes made")
               for call, result in zip(calls, results)):
            self.edited = True
            return None

        testing = progress.current.workflow == "test_generation"
        inspections = [(call, result) for call, result in zip(calls, results) if not result.is_error and (
            (call.name == "read" and result.content.strip())
            or (call.name == "grep" and result.metadata.get("matched_requested_file") is True)
        )]
        new_evidence = False
        if inspections:
            scope = scope_for(goal.spec, progress.current, progress)
            for call, result in inspections:
                raw = call.arguments.get("path")
                if not isinstance(raw, str) or not raw:
                    continue
                try:
                    cwd = scope.resolve(str(call.arguments.get("cwd") or scope.root))
                    path = scope.resolve(raw, cwd)
                except (ValueError, OSError, RuntimeError):
                    continue
                if testing:
                    if self._record_test_inspection(scope, path, result.content):
                        new_evidence = True
                elif scope.permits(path, write=True):
                    name = path.relative_to(scope.root).as_posix()
                    if name not in self.candidates:
                        self.candidates[name] = None
                        new_evidence = True

        if new_evidence or any(call.name not in EXPLORATION_TOOLS and not result.is_error
                               for call, result in zip(calls, results)):
            self.rounds_without_progress = 0
            return None
        if not calls:
            return None

        if testing:
            if not {"implementation", "test"} <= self.test_evidence.keys():
                return None
        elif not self.candidates:
            return None
        self.rounds_without_progress += 1
        threshold = TEST_ROUNDS_WITHOUT_EVIDENCE if testing else ROUNDS_WITHOUT_NEW_FILE
        if self.rounds_without_progress < threshold:
            return None

        self.nudged = True
        if testing:
            next_action = ("Check whether the inspected tests meet this step's reuse criteria, then add "
                           "the smallest missing test if needed."
                           if "reuse_existing_tests" in progress.current.constraints else
                           "Use the requested behavior and the local test pattern to write the smallest "
                           "regression test within the allowed test scope.")
            return (
                f"[Runtime] You inspected the implementation in {self.test_evidence['implementation']!r} "
                f"and existing tests in {self.test_evidence['test']!r}. "
                f"The last {threshold} tool rounds produced no new file reads or single-file matches in those areas. "
                f"{next_action} If an essential fact is still missing, identify it and make "
                "one focused inspection that can answer it. Follow the current step's completion instructions."
            )
        files = ", ".join(repr(path) for path in list(self.candidates)[-3:])
        verification = " then follow the plan's verification steps" if goal.spec.acceptance == "tests" else ""
        return (
            f"[Runtime] Exploration has continued for {ROUNDS_WITHOUT_NEW_FILE} tool rounds without identifying a new "
            f"editable candidate. Files already inspected: {files}. "
            "Use the current evidence to make the smallest justified change with edit or write"
            f"{verification}. If an essential fact is missing, state the concrete question and "
            "make one focused inspection that can answer it before deciding on a change. "
            "If you cannot proceed, report the specific blocker with goal_complete(status=\"blocked\", reason=...)."
        )

    def _record_test_inspection(self, scope, path, content: str) -> bool:
        if path.suffix != ".py" or not scope.permits(path, write=False):
            return False
        relative = path.relative_to(scope.root)
        policy = scope.file_policy
        test_file = path.name.startswith("test_") or path.name.endswith("_test.py")
        if policy and policy.test_roots:
            under_tests = any(relative.is_relative_to(root) for root in policy.test_roots)
        else:
            if any(part.startswith(".") or part in ("_scratch", "__pycache__", "site-packages")
                   for part in relative.parts[:-1]):
                return False
            under_tests = test_file or any(part in ("test", "tests", "testing") for part in relative.parts[:-1])
        if under_tests:
            role = "test" if test_file else "fixture"
        elif policy and relative.is_relative_to(policy.implementation):
            role = "implementation"
        elif policy is None and (relative.parts[0] == "src" or len(relative.parts) == 1
                                 or (path.parent / "__init__.py").is_file()):
            role = "implementation"
        else:
            return False
        name = relative.as_posix()
        key = (name, hash(content))
        if key in self.inspected_results:
            return False
        self.inspected_results.add(key)
        self.test_evidence[role] = name
        return True

    def _reset(self, step: int | None) -> None:
        self.step = step
        self.candidates.clear()
        self.test_evidence.clear()
        self.inspected_results.clear()
        self.rounds_without_progress = 0
        self.nudged = False
        self.edited = False
