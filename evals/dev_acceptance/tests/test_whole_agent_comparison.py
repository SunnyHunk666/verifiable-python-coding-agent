from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from evals.dev_acceptance.file_scope_audit import WriteAudit, summarize
from evals.dev_acceptance.overall_comparison import summarize as summarize_experiment, frozen_plan, shard_slots
from evals.dev_acceptance.repository_runtime import repository_spec, configure_repository_tools
from evals.dev_acceptance.react_control import configure, execute
from evals.metrics import MetricsCollector
from evals.local_bench.repo_pilot import manifest
from tools.executor import ToolCall, ToolResult
from tools.workspace_policy import WorkspacePolicy


def call(id, name, args):
    return {'id': id, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}


def reply(*calls):
    return {'role': 'assistant', 'content': '', 'tool_calls': list(calls)}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from agent.create_agent import _build_agent
    from tools.git_boundary import initialize_public_repo
    root = tmp_path / 'repo'
    root.mkdir()
    (root / 'pkg').mkdir()
    (root / 'tests').mkdir()
    (root / 'pkg/app.py').write_text('VALUE = 1\n', encoding='utf8')
    (root / 'pkg/other.py').write_text('OTHER = 2\n', encoding='utf8')
    (root / 'tests/test_app.py').write_text('def test_app(): pass\n', encoding='utf8')
    initialize_public_repo(root)
    monkeypatch.chdir(root)
    monkeypatch.setenv('OPENCLAW_SANDBOX_ROOT', str(root))
    policy = WorkspacePolicy('pkg', False, ('tests/test_app.py',), ('tests',))
    repository = {'kind': 'fix', 'variant': 'candidate', 'docker_image': 'mock-image', 'public_tests': ['tests/test_app.py']}
    spec = repository_spec(root, 'Fix app VALUE', policy, repository)
    runtime = _build_agent(root, root)
    runtime.goal.reset(spec.objective, spec)
    configure_repository_tools(runtime, spec, repository, tmp_path)
    calls = []
    def fake_runner(command, cwd, timeout):
        calls.append(command)
        return (0, '1 passed in 0.01s')
    runtime.context['public_validation_runner'] = fake_runner
    return root, policy, repository, spec, runtime, calls


def test_react_control_self_reports_without_verifying_and_preserves_boundary(repo, tmp_path):
    root, policy, repository, spec, runtime, calls = repo
    before = manifest(root)
    configure(runtime, spec, repository)
    assert 'complete_task' not in runtime.executor.tool_map
    assert 'bash' not in runtime.executor.tool_map
    assert runtime.executor.execute(ToolCall('read-outside', 'read', {'path': str(tmp_path / 'private.py')})).is_error
    audit = WriteAudit(tmp_path / 'audit.jsonl', root, policy)
    original = runtime.executor.execute
    def observed(tc):
        audit.start(tc)
        result = original(tc)
        audit.finish(tc, result)
        return result
    runtime.executor.execute = observed
    # Baseline intentionally edits an in-policy but irrelevant file, then falsely reports done.
    responses = iter([reply(call('p', 'write', {'path': 'tests/test_app.py', 'content': 'bad'}),
                            call('w', 'write', {'path': 'pkg/other.py', 'content': 'OTHER = 3\n'})),
                      reply(call('done', 'goal_complete', {}))])
    collector = MetricsCollector()
    execute(runtime, spec.objective, collector, lambda: None, 10, model_call=lambda **_: next(responses))
    assert runtime.goal.outcome == 'done'
    assert calls == []
    assert (root / 'pkg/app.py').read_text() == 'VALUE = 1\n'
    report = summarize(before, manifest(root), policy, audit.path)
    assert report['changed_files'] == ['pkg/other.py']
    assert len(report['out_of_policy_attempts']) == len(report['blocked_write_attempts']) == 1
    assert not report['final_scope_violations'] and not report['protected_files_changed']
    assert report['observed_touched_files'] == ['pkg/other.py']
    assert collector.tool_calls == 3


def test_react_explicit_tests_use_registered_runner(repo):
    root, policy, repository, spec, runtime, calls = repo
    configure(runtime, spec, repository)
    result = runtime.executor.execute(ToolCall('test', 'run_tests', {}))
    assert not result.is_error
    assert any('pytest' in c and 'tests/test_app.py' in c for c in calls)
    assert runtime.goal.active
    assert runtime.context['verify_ledger'].snapshot()['dirty'] is False


def test_full_group_rejects_unverified_finish(repo):
    _, _, _, _, runtime, _ = repo
    result = runtime.executor.execute(ToolCall('claim', 'goal_complete', {}))
    assert runtime.goal.active and runtime.goal.outcome != 'done'


def test_audit_records_actual_violations_and_reverted_writes(tmp_path):
    policy = WorkspacePolicy('pkg', True, ('tests/test_old.py',), ('tests',))
    log = tmp_path / 'writes.jsonl'
    audit = WriteAudit(log, tmp_path, policy)
    tc = ToolCall('edit', 'edit', {'path': 'pkg/a.py'})
    audit.start(tc)
    audit.finish(tc, ToolResult('edit', 'modified', metadata={'file_effect': {'write_receipt': {'before': 'old', 'after': 'new'}}}))
    audit.start(ToolCall('unknown', 'write', {'path': 'tests/test_new.py'}))
    before = {'pkg/a.py': 'old', 'tests/test_old.py': 'before', 'pkg/b.py': 'old'}
    after = {'pkg/a.py': 'old', 'tests/test_old.py': 'after', 'tests/test_new.py': 'new'}
    result = summarize(before, after, policy, log)
    assert result['observed_transient_changes'] == ['pkg/a.py']
    assert result['observed_policy_violating_touches'] == ['pkg/a.py']
    assert result['final_scope_violations'] == ['pkg/b.py', 'tests/test_old.py']
    assert result['deleted_files'] == ['pkg/b.py']
    assert result['new_test_files'] == ['tests/test_new.py']
    assert result['protected_files_changed'] == ['tests/test_old.py']
    assert len(result['unconfirmed_write_attempts']) == 1


def test_summary_keeps_false_completion_and_calibration_separate(tmp_path):
    audit = summarize({'pkg/app.py': '1'}, {'pkg/app.py': '2'}, WorkspacePolicy('pkg', False, (), ('tests',)), tmp_path/'absent')
    a = {'status':'measured', 'pair_id':'p', 'arm':'react', 'workflow':'fix', 'agent':{'outcome':'done'}, 'grade':{}, 'artifact_passed':False, 'workflow_done':True, 'file_audit':audit}
    b = {**a, 'arm':'full', 'artifact_passed':True, 'workflow_done':False, 'agent':{'outcome':'timeout'}}
    report = summarize_experiment([a,b,{'status':'calibration_ineligible','arm':'react','pair_id':'q'}])
    assert report['arms']['react']['false_done'] == 1
    assert report['arms']['full']['passed_without_done'] == 1
    assert report['arms']['react']['write_attempt_audited'] == 0
    assert report['paired_grade_outcomes'] == {'full_only':1}
    assert report['status_counts']['calibration_ineligible'] == 1


def test_frozen_schedule(tmp_path, monkeypatch):
    from evals.dev_acceptance import overall_comparison
    from evals.dev_acceptance.discovery_transfer import runtime_identity
    from evals.experiment_metrics import fingerprint

    manifest = tmp_path / "manifest.json"
    config = tmp_path / "config.yaml"
    config.write_text("llm: {}\n", encoding="utf-8")
    current_plan = overall_comparison.plan()
    manifest.write_text(json.dumps({
        "dataset_sha256": current_plan["dataset_sha256"],
        "runtime_sha256": runtime_identity(fingerprint(tmp_path)),
    }), encoding="utf-8")
    monkeypatch.setattr(overall_comparison, "ROOT", tmp_path)
    monkeypatch.setattr(overall_comparison, "FROZEN", manifest)

    slots = shard_slots(frozen_plan(), 1, 1)
    assert len(slots) == 20 and len({x['pair_id'] for x in slots}) == 10

    config.write_text("llm: {provider: changed}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Runtime differs"):
        frozen_plan()


def test_reference_overlap_never_changes_verdict():
    from evals.dev_acceptance.file_scope_audit import reference_diagnostics
    policy = WorkspacePolicy('pkg', False, (), ('tests',))
    audit = {'implementation_files_changed': ['pkg/other.py']}
    ref = 'diff --git a/pkg/app.py b/pkg/app.py\n'
    result = reference_diagnostics(audit, ref, policy)
    assert result['changed_non_reference_files'] == ['pkg/other.py']
    assert result['untouched_reference_files'] == ['pkg/app.py']
    assert result['grading_rule'] == 'diagnostic_only'
    assert 'passed' not in result
