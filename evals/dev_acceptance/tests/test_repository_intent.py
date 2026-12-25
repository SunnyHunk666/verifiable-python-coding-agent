from dataclasses import replace

import pytest

from agent.contracts import requires_paired_tests, scope_for
from evals.dev_acceptance.repository_intent import bind_request, resolve_request
from tools.workspace_policy import WorkspacePolicy


@pytest.fixture
def repository(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "pytest.ini").touch()
    policy = WorkspacePolicy("src", False, ("tests/test_existing.py",), ("tests",))
    env = dict(python="python", package_root="src", docker_image="test-image", variant="candidate",
               public_tests=["tests/test_existing.py"], public_nodes=[])
    return tmp_path, policy, env


def test_routing_uses_user_delivery_within_host_permissions(repository):
    root, policy, env = repository
    tests, _ = resolve_request("只写一个回归测试，复现连续读取丢失异常的问题，源码先别动。", root)
    fix, _ = resolve_request("修复第二次读取丢失异常的问题，并补一条回归测试。", root)
    for decision, misleading_kind, only in [(tests, "fix", True), (fix, "test_generation", False)]:
        spec, profile = bind_request(decision, policy, {**env, "kind": misleading_kind})
        scope = scope_for(spec, spec.plan.tasks[0])
        assert spec.file_policy.tests_only is only
        assert spec.risk_tier == decision.spec.risk_tier
        assert profile["kind"] != misleading_kind
        assert requires_paired_tests(spec) is (not only)
        assert scope.permits(root / "src/model.py", write=True) is (not only)
        assert scope.permits(root / "tests/test_new.py", write=True)
        assert not scope.permits(root / "tests/test_existing.py", write=True)
    with pytest.raises(ValueError, match="granted scope"):
        bind_request(fix, replace(policy, tests_only=True), env)
    with pytest.raises(ValueError, match="reproduction"):
        bind_request(replace(tests, spec=replace(tests.spec, acceptance="tests")), policy, env)
    for environment in ({**env, "docker_image": None}, {**env, "variant": "baseline"}, {**env, "public_tests": []}):
        with pytest.raises(ValueError):
            bind_request(fix, policy, environment)


def test_binding_keeps_narrower_contracts_closed(repository):
    root, policy, env = repository
    fix, _ = resolve_request("修复第二次读取丢失异常的问题，并补一条回归测试。", root)
    for narrower in (replace(fix.spec, scope=("src/model.py",)), replace(fix.spec, write_scope=("tests",))):
        with pytest.raises(ValueError, match="narrower"):
            bind_request(replace(fix, spec=narrower), policy, env)
    steps = fix.spec.plan.tasks
    first_test = (replace(steps[1], depends_on=()), replace(steps[0], depends_on=(0,)), steps[2])
    reordered = replace(fix.spec, plan=replace(fix.spec.plan, tasks=first_test))
    with pytest.raises(ValueError, match="order"):
        bind_request(replace(fix, spec=reordered), policy, env)
