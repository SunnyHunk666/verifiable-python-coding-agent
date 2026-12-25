"""Render the goal message and the current plan step's requirements."""
from __future__ import annotations

from agent.runtime.goal_state import GoalState
from agent.verification.test_conflict import TEST_ONLY_GUIDANCE, is_test_only_plan


_ACCEPTANCE_INSTRUCTIONS = {
    "tests": (
        "Acceptance: run the project's tests/checks with run_tests and see them pass. "
        "If they fail, fix the cause and run again."
    ),
    "repro": (
        "Acceptance: reproduce the reported failure first, then show that it no longer "
        "reproduces. Report the exact commands and their real output."
    ),
    "script_runtime": (
        "Acceptance: reproduce the registered Python script failure in Docker before editing. "
        "After repair submission run the same registered script successfully. Do not run host commands."
    ),
    "evidence": (
        "Acceptance: run the closest available check (test, script, import, or command) "
        "and report its real output. If nothing can run, state exactly how you confirmed "
        "the change — do not invent a test result."
    ),
    "none": (
        "Acceptance: this goal explicitly requires no test run. Do not claim a test "
        "result you did not see."
    ),
}


def _current_requirements(goal: GoalState) -> str:
    progress = getattr(goal, "progress", None)
    task = progress.current if progress is not None else None
    if not getattr(goal, "active", False) or task is None:
        return ""
    if task.workflow == "discovery" and progress.index + 1 < len(progress.plan.tasks):
        from agent.planning.discovery_binding import binding_hint
        from agent.planning.stage_scope import stage_scope_hint
        from agent.planning.creation_scope import creation_scope_hint
        # Refreshed each ReAct model turn, including after a preceding
        # implementation receipt advances the cursor inside Flow.run.
        hint = " ".join(filter(None, (binding_hint(progress, progress.index+1), stage_scope_hint(progress, progress.index+1),
                                      creation_scope_hint(progress.plan.tasks[progress.index+1]))))
        return f"Current step {progress.index} (read-only discovery): {hint}" if hint else ""
    if not task.requirements and task.test_subjects is None:
        return ""
    target = f" in {task.target_file}" if task.target_file else ""
    lines = [f"Current step {progress.index} requirements from the user ({task.workflow}{target}):"]
    for number, requirement in enumerate(task.requirements, 1):
        symbol = f" [{requirement.target_symbol}]" if requirement.target_symbol else ""
        lines.append(f"{number}.{symbol} {requirement.value}")
    if task.test_subjects is not None:
        from agent.planning.discovery_binding import effective_test_subjects
        subjects = effective_test_subjects(progress, progress.index)
        for subject in subjects:
            lines.append(f"Test subject: {subject.file or '(discover subject)'}"
                         + (f"::{subject.symbol}" if subject.symbol else "")
                         + f"; purpose={subject.purpose}; related implementation steps={list(subject.related_steps)}.")
        lines.append("Write executable pytest test functions for these subjects. Passing unrelated existing tests is not test delivery evidence.")
        if is_test_only_plan(goal.spec):
            lines.append(TEST_ONLY_GUIDANCE)
        if any(subject.related_steps for subject in subjects) and goal.spec.acceptance == "tests":
            lines.append("Register this test step with complete_task before final run_tests; the runtime will compare the associated versions in isolated copies.")
    lines.append("Address all of these in this step; a file-change receipt alone is not behavioral verification.")
    return "\n".join(lines)


def goal_message(goal: GoalState) -> dict[str, str]:
    """创建写入历史的 goal 提醒消息。

    「已验证」在这里必须落到一个**具体动作**上。原先只写 "fully complete and
    verified" —— 那是个形容词，模型完全可以自己认定「我认为验证过了」然后收工，
    没有任何东西可以核对。改成要求它跑一次 run_tests 并看到通过，
    这句话才可执行、可核对。

    有 spec 时再补一句验收口径：同一个「完成」，可能是「测试全绿」，
    也可能是「复现不再出现」。不写清楚，模型只能按默认的 tests 猜。
    """
    from agent.safety.tool_guard import REPOSITORY_EVAL_SOURCES
    from agent.verification.completion_gate import (
        public_reproduction_profile, requires_paired_tests, requires_project_build,
    )

    spec = getattr(goal, "spec", None)
    repository_eval = getattr(spec, "source", "") in REPOSITORY_EVAL_SOURCES
    acceptance = getattr(spec, "acceptance", "") if spec is not None else ""
    test_only = is_test_only_plan(spec)
    if getattr(spec, "source", "") == "repository-pilot-candidate":
        if requires_paired_tests(spec):
            procedure = ("Deliver the implementation change and new regression test files in step 0. "
                         "Write them in either order. Run run_tests({}) before submitting all changed files together. "
                         "The public suite must pass and the same new tests must expose the change on the original "
                         "implementation and pass on the submitted implementation. Inspect the comparison and revise as needed. ")
            if requires_project_build(spec):
                procedure += "After step 0 is submitted, run the registered project build."
            if public_reproduction_profile(spec):
                procedure += " The registered public issue example must also show the expected behavior on the submission."
        elif public_reproduction_profile(spec):
            procedure = ("Run run_tests({}) before submitting the patch. Review the public suite and the registered "
                         "issue example on the original and current versions. Fix the reported path until both checks "
                         "are satisfied, then register your changed files with complete_task.")
        elif requires_project_build(spec):
            procedure = (
                "Keep generated test data in pytest tmp_path and use test output for diagnostics. "
                "Make the implementation change. Once the patch is ready, send one ordered tool batch: "
                "complete_task(step_id=0, artifacts=[<changed file paths>]), then run_tests({}) for the full public "
                "suite, then run_project_command(operation='build'). The runtime executes the batch in order and "
                "finishes when both checks pass for the current workspace."
            )
        elif acceptance == "tests":
            procedure = (
                "Once the first behavior-changing edit is ready, run run_tests({}) for early feedback. "
                "When the artifacts are ready, batch run_tests({}) followed by "
                "complete_task(step_id=0, artifacts=[...], require_passing_tests=true). "
                "A current passing result can be reused after unchanged inputs. "
                "The runtime closes the final verification step after a passing batch."
            )
        else:
            procedure = (
                "Start with one minimal regression test for the issue's public reproduction or documented behavior. "
                "Use nearby tests for fixture and assertion patterns. Each assertion should follow from the issue "
                "or the documented contract. Prefer structured outcomes such as assert_outcomes, return values, "
                "exception types, or observed state. Assert exact output text only when the text itself is required. "
                "Add another scenario only when it covers a distinct behavior required by the issue. "
            )
            if acceptance == "buggy_regression":
                if required := getattr(spec, "required_behaviors", ()):
                    from tools.verification.behavior_review import XFAIL_BEHAVIORS
                    procedure += "Preserve these explicitly required behaviors: " + ", ".join(
                        f"{key} ({XFAIL_BEHAVIORS[key]})" for key in required) + ". "
                procedure += (
                    "Run run_tests with paths set to the space-separated new test files on this buggy version. Inspect the failing "
                    "test body against the reported behavior. If all pass, revise the reproduction. Correct "
                    "collection or fixture errors. Then complete_task(step_id=0, artifacts=[<all new files>]) "
                    "and goal_complete({}). The independent grader also checks the fixed version."
                )
            else:
                procedure += (
                    "As soon as the regression is ready, submit one ordered tool batch: "
                    "write the new test_*.py file(s), then complete_task(step_id=0, artifacts=[<new test file paths>]), "
                    "then goal_complete({}). The runtime processes the calls in order. "
                    "The grader runs the generated tests on both repository versions."
                )
        return {"role": "user", "content": (
            f"{goal.text}\n\nAllowed write roots: {', '.join(spec.write_scope)}. "
            "Existing tests and repository configuration are read-only. "
            + procedure
        )}
    extra = ""
    if acceptance:
        extra = "\n\n" + (TEST_ONLY_GUIDANCE if test_only else _ACCEPTANCE_INSTRUCTIONS.get(
            acceptance, _ACCEPTANCE_INSTRUCTIONS["evidence"]))
        workspace = getattr(spec, "workspace_root", None)
        if workspace:
            extra += f"\nWorkspace: {workspace}"
        scope = getattr(spec, "scope", ())
        if scope:
            extra += "\nExplicitly mentioned paths: " + ", ".join(scope)
        progress = getattr(goal, "progress", None)
        if progress is not None and progress.current is not None:
            task = progress.current
            from agent.safety.task_scope import scope_for
            current_scope = scope_for(spec, task, progress)
            extra += (f"\nTask step {progress.index + 1}/{len(progress.plan.tasks)}: "
                      f"{task.workflow} ({task.action}/{task.operation}). "
                      "For tests acceptance, the runtime finishes once mutation steps are recorded "
                      "and run_tests has passed for the full suite at the current revision. "
                      f"\nRead scope: {spec.read_scope}; write scope: {current_scope.write}. ")
            if task.workflow == "discovery":
                following = progress.plan.tasks[progress.index + 1]
                extra += (f"\nRead-only discovery for {following.workflow}. Inspect the relevant Python source "
                          f"using read, then call complete_task(step_id={progress.index}, write_paths=[...], "
                          "evidence='why these paths address the next step'). Use exact relative paths. "
                          "Omit artifacts (or use an empty list) and omit require_passing_tests. "
                          "Do not edit files or run final acceptance tests during discovery. "
                          "Register only paths needed by the immediately following step, not paths for later tasks. "
                          "For tests prefer the existing test directory and naming convention. "
                          "When creating a module use ls on its destination directory and select a new filename. "
                          "The next step can edit only registered paths.")
                if task.target_file:
                    extra += f" Read the subject file {task.target_file}."
            else:
                extra += (f"Use complete_task(step_id={progress.index}, artifacts=[...]) for this step. "
                          "Record the artifacts for each implementation and test-writing step with complete_task. "
                          "Use file tools for edits and run_tests for test execution.")
            if getattr(spec, "runtime_profile", None):
                extra += (f"\nRegistered Python script: {spec.runtime_profile.entrypoint}. "
                          "In discovery call run_project({}) to observe a real failure before registering write paths. "
                          "After the fix, register the repair with complete_task, then call run_project({}) again. "
                          "No shell command is accepted. If the original failure is not reproduced or the environment is blocked, report the blocker. "
                          + ("Also run run_tests({}) after the repair; it uses the same Docker environment." if acceptance == "tests" else "No pytest suite is required for this script-only profile."))
            if task.target_symbol:
                extra += f"\nTarget symbol: {task.target_symbol} in {task.target_file}."
            if requirements := _current_requirements(goal):
                extra += "\n" + requirements
            if task.workflow != "discovery" and acceptance == "tests" and not getattr(spec, "runtime_profile", None):
                from agent.verification.structured_pairs import requires_structured_pairs
                if requires_structured_pairs(spec):
                    extra += ("\nThis plan requires isolated paired verification for tests associated with implementation changes. "
                              "Register each implementation and test-writing step with complete_task before the final run_tests({}). "
                              "The runtime captures original implementation bytes before edits and compares the submitted tests "
                              "on isolated copies. Tests must pass on the current implementation and distinguish the associated "
                              "change in the test body; collection or setup errors alone do not qualify. "
                              "Do not manually restore old implementations in the live workspace. "
                              "Earlier run_tests results can provide feedback but cannot replace final paired evidence.")
                else:
                    extra += ("\nWhen final artifacts are ready, submit one ordered tool batch: run_tests({}) first, "
                              "then complete_task for each remaining implementation or test-writing step with "
                              "its artifacts and require_passing_tests=true. If tests fail the steps stay open "
                              "for correction. Passing the batch finishes the final verification automatically. "
                              "Inspect related files in one tool batch when possible.")
            if task.workflow == "test_generation":
                if "reuse_existing_tests" in task.constraints:
                    extra += "\nThis step can be satisfied by reporting adequate existing tests."
                extra += ("\nAssert documented behavior only. Do not constrain exception messages "
                          "or internal implementation details unless the specification requires them. "
                          "Derive expected values from the specification, never by sampling the current implementation. "
                          "Use calculate(expressions=[...]) to batch numeric expectations when needed; "
                          "simple expected values can be derived directly.")
                if not repository_eval:
                    extra += (" If a temporary check is necessary, use scratch_check (automatic cleanup, print "
                              "output available). Do not create probe files in tests or deliberately fail tests "
                              "to print values. Write the requested real tests, then use run_tests; "
                              "scratch checks do not count as acceptance.")
        policy = getattr(spec, "file_policy", None)
        checks = getattr(spec, "requirement_checks", ())
        if checks:
            extra += "\nRequired user/host registered pytest checks (protected existing tests):\n" + "\n".join(
                f"step {c.step_id} requirement {c.requirement_id}: {c.nodeid}" for c in checks)
            extra += ("\nThese specific tests must have actual passing setup, call and teardown evidence. "
                      "If the full suite does not collect them, run them explicitly with run_tests(paths=...) "
                      "then retain a current full-suite passing record.")
        if policy is not None:
            extra += ("\nPersistent file policy (also restricted by the write scope above): add only test_*.py files. "
                      + ("Implementation is read-only. " if policy.tests_only else f"Implementation edits allowed in {policy.implementation}. ")
                      + ("Existing tests and repository configuration are read-only. "
                         if policy.test_roots else "Protected files (keep unchanged): " + ", ".join(policy.protected))
                      + ".")
            if not repository_eval:
                extra += " Temporary checks belong in scratch_check; no manual cleanup is needed."

    return {
        "role": "user",
        "content": (
            "Complete this goal fully:\n\n"
            f"{goal.text}\n\n"
            "Treat the goal text above as the whole task. Do not infer extra file, code, "
            "or project work unless the goal explicitly asks for it. Do not stop at only "
            "a plan, partial progress, or suggested next steps. Use tools only when the "
            "goal explicitly requires them. If this is a simple chat goal, reply directly.\n\n"
            + ("" if acceptance == "none" or test_only else "If you changed any code, do not assume it works. Before calling "
            "goal_complete, call run_tests and read the real output. If it fails, fix "
            "the cause and run it again. Only call goal_complete once you have seen it "
            "pass, or once you have established that this environment has nothing to run.")
            + extra
        ),
    }
