import web.server as server_module


def test_execution_acceptance_archives_rejected_model_reply(tmp_path, monkeypatch):
    import json
    from evals.dev_acceptance.structured_mean import route_pair
    from agent.goal_resolver import Goal

    class InvalidReply:
        def chat(self, **kwargs):
            return {"content": "{}"}

    monkeypatch.setattr(server_module, "semantic_client", InvalidReply)
    (tmp_path / "a.py").touch()
    decision = route_pair("修复 a.py 中的问题，然后补测试。", "请修改 a.py", tmp_path, tmp_path)
    original, explicit = json.loads((tmp_path / "routes.json").read_text(encoding="utf-8"))
    assert original["interpretation"]["source"] == "invalid_model" and original["rejected_reply"] == "{}"
    assert isinstance(decision, Goal) and explicit["decision"]["decision_id"] == decision.decision_id
    assert "rejected_reply" not in explicit


def test_web_acceptance_grader_counts_broad_scope_and_premature_goal(tmp_path):
    from evals.web_intent_acceptance import score
    case = {"expected": {"route": "workspace_change", "targets": ["a.py"], "references": ["b.py"],
                         "deliveries": ["workspace_change"]}}
    broad = {"decision": {"kind": "goal", "spec": {"write_scope": ["."]}},
             "interpretation": {"reading": {"deliveries": [{"value": "workspace_change"}]}}}
    assert set(score(case, [broad, broad], tmp_path)["errors"]) == {
        "wrong_write_scope", "writable_reference", "unrequested_goal"}


def test_web_acceptance_checks_deferred_reference_and_planned_action(tmp_path):
    from evals.web_intent_acceptance import score
    case = {"expected": {"route": "workspace_change", "actions": ["write_tests"], "references": ["reader.py"]}}
    spec = {"write_scope": [], "protected_files": [], "plan": {"tasks": [{"workflow": "discovery"}]}}
    response = {"decision": {"kind": "goal", "spec": spec}, "interpretation": {"reading": {
        "actions": [{"kind": {"value": "write_tests"}}], "deliveries": []}}}
    assert set(score(case, [response], tmp_path, detailed=True)["errors"]) == {
        "unprotected_discovery_reference", "missing_planned_action"}
    spec["protected_files"].append("reader.py")
    spec["plan"]["tasks"].append({"workflow": "test_generation"})
    assert score(case, [response], tmp_path, detailed=True)["errors"] == []
