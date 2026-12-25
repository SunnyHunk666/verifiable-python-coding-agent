"""Resolve a user request and bind supported plans inside an isolated repository fixture."""
from dataclasses import replace
from pathlib import Path

from evals.legacy_goal_fixtures import Goal, SessionContext, resolve_goal
from evals.legacy_intent_baseline import classify
from .repository_runtime import repository_spec


def resolve_request(text, workspace):
    cascade = classify(text)
    decision = resolve_goal(text, cwd=workspace, cascade_result=cascade,
                            session=SessionContext(), transport="eval")
    return decision, cascade


def bind_request(decision, policy, environment):
    """Build an executor contract. Caller retains responsibility for any required confirmation."""
    if not isinstance(decision, Goal):
        raise ValueError("request has no executable goal")
    spec = decision.spec
    tasks = spec.plan.tasks
    if (spec.scope or spec.read_scope != (".",) or str(Path(spec.workspace_root).resolve()) not in spec.write_scope
            or spec.file_policy is not None or spec.required_behaviors
            or any(t.target_file or t.target_symbol for t in tasks)):
        raise ValueError("target-specific contracts require a narrower binding")
    flows = tuple(t.workflow for t in tasks)
    kinds = {("test_generation", "verification"): "test_generation",
             ("bugfix", "test_generation", "verification"): "fix",
             ("feature", "test_generation", "verification"): "feature"}
    kind = kinds.get(flows)
    if kind is None or spec.acceptance not in ("tests", "repro"):
        raise ValueError("unsupported delivery order or acceptance")
    for index, task in enumerate(tasks):
        constraints = ("implementation_read_only",) if task.workflow == "test_generation" else ()
        operations = {"verification": "run", "test_generation": "create", "bugfix": "modify", "feature": "create"}
        if (task.constraints != constraints or task.depends_on != ((index - 1,) if index else ())
                or task.operation != operations[task.workflow]):
            raise ValueError("unsupported step restrictions")
    regression = kind == "test_generation"
    if regression and spec.acceptance != "repro":
        raise ValueError("test generation has no explicit reproduction acceptance")
    if not regression and (policy.tests_only or spec.acceptance != "tests"):
        raise ValueError("implementation exceeds the granted scope or acceptance")
    if environment.get("variant") != "candidate" or not environment.get("docker_image") or not policy.test_roots:
        raise ValueError("isolated repository verification unavailable")
    if not regression and not environment["public_tests"]:
        raise ValueError("no public implementation validation suite configured")
    # Environment describes installed verification capabilities, never the annotated task kind.
    repo = {k: environment[k] for k in ("package_root", "python", "public_tests", "public_nodes", "docker_image")}
    repo.update(kind=kind, variant="candidate")
    if regression:
        repo["observe_regression"] = True
        for key in ("behavior_profile", "required_behaviors"):
            if environment.get(key):
                repo[key] = environment[key]
    else:
        repo["require_regression_tests"] = True
        for key in ("build_profile", "public_reproduction"):
            if environment.get(key):
                repo[key] = environment[key]
    bound = repository_spec(spec.workspace_root, spec.objective, replace(policy, tests_only=regression), repo)
    return replace(bound, risk_tier=spec.risk_tier, policy_version=spec.policy_version), repo
