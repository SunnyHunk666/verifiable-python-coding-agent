"""意图调试台的 HTTP 契约测试。

这里测的不是「页面好不好看」，而是三件会静默坏掉的事：
  1. 网页端和 CLI 是不是同一套判定 —— 不能网页一套、命令行一套；
  2. 跨轮澄清的 pending 是否真的被服务端记住（前端只是展示）；
  3. reset 是否真的丢掉 pending，而不是只清了浏览器显示。
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from agent.routing import structured_turn
import web.server as server_module
from telemetry.decision_log import NullRecorder
from web.server import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolate_telemetry(monkeypatch, tmp_path):
    """测试不能往真实的 .openclaw/ 里写日志或反馈。"""
    monkeypatch.setattr(server_module, "RECORDER", NullRecorder())
    monkeypatch.setattr(server_module, "semantic_client", lambda: None)
    monkeypatch.setattr(
        server_module, "_FEEDBACK_PATH", tmp_path / "feedback.jsonl")
    return tmp_path


def _session() -> str:
    return f"test-{uuid.uuid4().hex}"


def _analyze(text: str, cwd, session_id: str | None = None):
    return client.post(
        "/api/analyze",
        json={"session_id": session_id or _session(), "text": text, "cwd": str(cwd)},
    )


_CODE = "```python\nprint(1 / 0)\n```"


def test_index_and_health():
    page = client.get("/")
    assert page.status_code == 200
    assert "意图调试台" in page.text

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["ok"] is True


def test_default_router_returns_structured_material(tmp_path):
    body = _analyze(_CODE, tmp_path).json()

    assert body["router"] == "structured"
    assert body["decision"]["kind"] == "chat"
    assert body["interpretation"]["reading"]["expression"]["value"] == "material"
    assert body["pending"] is None
    assert "cascade" not in body and "signals" not in body


def test_removed_router_is_rejected(tmp_path):
    response = client.post("/api/analyze", json={"text": _CODE, "cwd": str(tmp_path), "router": "cascade"})
    assert response.status_code == 422


def test_feedback_is_recorded_and_validated(_isolate_telemetry):
    before = client.get("/api/feedback").json()["count"]

    ok = client.post(
        "/api/feedback",
        json={
            "session_id": _session(),
            "decision_id": "abc123",
            "action": "accept",
        },
    )
    assert ok.status_code == 200
    assert ok.json()["recorded"] == before + 1
    assert _isolate_telemetry.exists(), "反馈必须落盘，否则重启即丢"

    bad = client.post(
        "/api/feedback",
        json={"session_id": _session(), "decision_id": "abc123", "action": "maybe"},
    )
    assert bad.status_code == 400


def test_decision_id_is_stable_between_payload_and_log(tmp_path):
    """前端拿到的 id 必须就是决策对象里的 id，否则反馈无法回连决策。"""
    body = _analyze("帮我修一下 pkg/mod.py 的 bug", tmp_path).json()

    assert body["decision_id"]
    assert body["decision"]["decision_id"] == body["decision_id"]


def test_missing_cwd_is_reported_not_crashed(tmp_path):
    missing = tmp_path / "does-not-exist"

    body = _analyze("帮我写个函数", missing).json()

    assert body["cwd_exists"] is False
    assert body["decision"]["kind"] == "clarify"
    assert body["decision"]["reason"] == "missing_workspace"



def test_structured_preview_explicit_scope_and_clarification(tmp_path, monkeypatch):
    class Unavailable:
        def chat(self, **kwargs):
            raise TimeoutError()
    monkeypatch.setattr(server_module, "semantic_client", Unavailable)
    for filename in ("a.py", "b.py", "c.py"):
        (tmp_path / filename).touch()
    sid = _session()

    def post(text, **extra):
        return client.post("/api/analyze", json={"session_id": sid, "text": text, "cwd": str(tmp_path)} | extra).json()

    assert post("请修改 a.py")["decision"]["spec"]["write_scope"] == ["a.py"]
    assert post("解释一个复杂的概念。")["decision"]["kind"] == "clarify"
    post("先对比 a.py 和 b.py。")
    assert post("把它改成和 c.py 一样。")["decision"]["kind"] == "clarify"
    reply = post("b.py")
    assert reply["interpretation"]["source"] == "target_reply"
    spec = reply["decision"]["spec"]
    assert spec["write_scope"] == ["b.py"] and spec["read_scope"] == ["b.py", "c.py"]
    assert spec["plan"]["tasks"][0]["target_file"] == "b.py"
    assert all(p.read_bytes() == b"" for p in tmp_path.glob("*.py"))
    post("解释一下 a.py。")
    other = tmp_path / "other"
    other.mkdir()
    post("什么是浮点数？", cwd=str(other))
    assert post("把它改成和 c.py 一样。")["decision"]["kind"] == "clarify"
    post("解释一下 a.py。")
    client.post("/api/reset", json={"session_id": sid}).raise_for_status()
    assert post("把它改成和 c.py 一样。")["decision"]["kind"] == "clarify"


@pytest.mark.parametrize("text", ["请修改 ../outside.py", "请修改 missing.py", "请修改 .git/config.py"])
def test_structured_preview_rejects_unbounded_file(tmp_path, text, monkeypatch):
    monkeypatch.setattr(server_module, "semantic_client", lambda: None)
    response = client.post("/api/analyze", json={"text": text, "cwd": str(tmp_path), "router": "structured"})
    decision = response.json()["decision"]
    assert decision["kind"] == "clarify" and "spec" not in decision


def test_explicit_self_applied_patch_cannot_become_a_goal(tmp_path, monkeypatch):
    from intent.interpretation import Claim, Action, Operand, Reading, Interpretation
    text = "Show me the patch for api.py. I will apply it myself."
    (tmp_path / "api.py").touch()
    reading = Reading(Claim("request", text), (Claim("workspace_change", text),),
                      (Action(Claim("modify", text), (Operand("api.py", "api.py"),)),))
    monkeypatch.setattr(structured_turn, "interpret", lambda *a, **kw: Interpretation("model", reading))
    response = client.post("/api/analyze", json={"text": text, "cwd": str(tmp_path), "router": "structured"})
    assert response.json()["decision"]["reason"] == "delivery_conflict"
    assert "spec" not in response.json()["decision"]


def test_web_default_creates_a_test_goal_without_claiming_user_named_delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(server_module, "semantic_client", lambda: pytest.fail("expected rule route"))
    (tmp_path / "module.py").touch()
    response = client.post("/api/analyze", json={"text": "帮我给module.py写一个测试用例",
                           "cwd": str(tmp_path), "router": "structured"})
    response.raise_for_status()
    body = response.json()
    assert body["interpretation"]["reading"]["deliveries"] == []
    assert body["pending"] is None and body["decision"]["kind"] == "goal"
    assert body["decision"]["spec"]["write_scope"] == []
    assert body["decision"]["spec"]["plan"]["tasks"][0]["target_file"] == "module.py"


@pytest.mark.parametrize(("extra", "source", "expected"), [
    ("", "src.py", "goal"),
    ("，src.py 保持原样", "src.py", "clarify"),
    ("", "test_src.py", "clarify"),
])
def test_structured_test_can_reference_an_earlier_edit(tmp_path, monkeypatch, extra, source, expected):
    from intent.interpretation import Action, Claim, Interpretation, Operand, Reading
    text = "修复 src.py，并在 test_src.py 写测试" + extra
    (tmp_path / "src.py").touch()
    def operand(name):
        return Operand(name, name)
    actions = (Action(Claim("modify", "修复"), (operand("src.py"),)),
               Action(Claim("write_tests", "写测试"), (operand("test_src.py"),), (operand(source),)))
    reading = Reading(Claim("request", text), (Claim("workspace_change", text),), actions)
    monkeypatch.setattr(structured_turn, "interpret", lambda *a, **kw: Interpretation("model", reading))
    response = client.post("/api/analyze", json={"text": text, "cwd": str(tmp_path), "router": "structured"})
    decision = response.json()["decision"]
    assert decision["kind"] == expected
    if expected == "goal":
        assert decision["spec"]["write_scope"] == ["src.py", "test_src.py"]
