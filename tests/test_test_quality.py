"""Real pytest controls for advisory quality scoring; no model API required."""
import os
from pathlib import Path
import sys

import pytest

from agent.create_agent import _build_agent
from agent.verification.test_quality import current_quality_rows
from tests.test_test_delivery import action, claim, resolve
from tools.executor import ToolCall
from tools.verification.mutation_analysis import Inventory


DISCOUNT = b"def discount(price):\n    if price >= 100:\n        return price * 0.8\n    return price\n"
NARROW = "from a import discount\ndef test_discount(): assert discount(200) == 160\n"
STRONG = ("import pytest\nfrom a import discount\n@pytest.mark.parametrize('price,expected', [(99,99),(100,80),(200,160)])\n"
          "def test_discount(price, expected): assert discount(price) == expected\n")


def make_case(root, monkeypatch, *, source=DISCOUNT, symbol="", existing=""):
    root = root.resolve()
    monkeypatch.setenv("OPENCLAW_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("OPENCLAW_AUTO_COMMIT", "0")
    monkeypatch.setenv("OPENCLAW_TEST_QUALITY", "1")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    (root / "a.py").write_bytes(source)
    (root / "test_old.py").write_text("def test_old(): assert True\n")
    if existing:
        (root / "test_new.py").write_bytes(existing.encode())
    text = f"给 a.py 中的 {symbol} 编写测试，保存到 test_new.py" if symbol else "给 a.py 编写测试，保存到 test_new.py"
    interpretation = action("write_tests", text, targets=("test_new.py",), subjects=("a.py",))
    if symbol:
        interpretation["test_subjects"] = [{**claim(symbol, f"a.py 中的 {symbol}"), "file": "a.py"}]
    spec = resolve(root, text, [interpretation])
    runtime = _build_agent(root, root)
    runtime.goal.reset(text, spec)
    seq = iter(range(100))
    def call(tool, **args):
        return runtime.executor.execute(ToolCall(str(next(seq)), tool, args))
    return runtime, call


def finish(runtime, call, body, *, run_first=False):
    assert not call("write", path="test_new.py", content=body).is_error
    if run_first:
        result = call("run_tests")
        assert result.metadata["test_ok"] and "test_quality" not in result.metadata
    submitted = call("complete_task", step_id=0, artifacts=["test_new.py"])
    assert submitted.metadata.get("step_receipt")
    result = submitted if run_first else call("run_tests")
    assert result.metadata.get("test_quality"), result.content
    rows = result.metadata["test_quality"]
    call("goal_complete")
    assert runtime.goal.outcome == "done"
    assert runtime.goal.completion["verification"]["test_quality"] == rows
    return rows[0]


@pytest.mark.parametrize("body,coverage,killed,survived", [
    ("def test_trivial(): int('1')\n", 0, 0, 2),
    (NARROW, 2, 1, 1),
    (STRONG, 3, 2, 0),
])
def test_real_quality_discriminates_weak_and_strong_tests(tmp_path, monkeypatch, body, coverage, killed, survived):
    runtime, call = make_case(tmp_path, monkeypatch)
    row = finish(runtime, call, body)
    assert row["status"] == "assessed", row
    counts = row["subjects"][0]["coverage"]
    assert counts["status"] == "observed" and counts["total"] == 3 and counts["executed"] == coverage
    assert row["killed"] == killed and row["survived"] == survived
    assert row["mutation_score"] == killed / 2
    assert (tmp_path / "a.py").read_bytes() == DISCOUNT


def test_existing_tests_in_same_file_do_not_count_towards_quality(tmp_path, monkeypatch):
    existing = "from a import discount\ndef test_existing(): assert discount(100) == 80\n"
    runtime, call = make_case(tmp_path, monkeypatch, existing=existing)
    row = finish(runtime, call, existing + "def test_trivial(): int('1')\n", run_first=True)
    assert row["targets"] == ["test_new.py::test_trivial"]
    assert row["killed"] == 0 and row["survived"] == 2
    assert row["subjects"][0]["coverage"]["executed"] == 0


def test_scoped_symbol_and_cache_invalidation(tmp_path, monkeypatch):
    source = DISCOUNT + b"\ndef unrelated(n):\n    return n + 1\n"
    runtime, call = make_case(tmp_path, monkeypatch, source=source, symbol="discount")
    assert not call("write", path="test_new.py", content=STRONG).is_error
    assert call("complete_task", step_id=0, artifacts=["test_new.py"]).metadata.get("step_receipt")
    first = call("run_tests")
    row = first.metadata["test_quality"][0]
    assert row["subjects"][0]["symbols"] == ["discount"]
    assert {m["symbol"] for m in row["mutants"]} == {"discount"}
    assert call("run_tests").metadata["test_quality_reused"]
    assert not call("run_tests", force=True).metadata["test_quality_reused"]
    (tmp_path / "a.py").write_bytes(source + b"\n# external change\n")
    call("goal_complete")
    assert runtime.goal.active and not current_quality_rows(runtime.goal, runtime.context["verify_ledger"])


def test_fixture_failures_are_not_counted_as_kills(tmp_path, monkeypatch):
    runtime, call = make_case(tmp_path, monkeypatch)
    body = ("import pytest\nfrom a import discount\n@pytest.fixture\ndef checked():\n"
            "    assert discount(100) == 80\n    return 1\ndef test_use(checked): assert checked == 1\n")
    row = finish(runtime, call, body)
    assert row["killed"] == 0 and row["unusable"] == 2 and row["mutation_score"] is None


def test_no_mutation_candidates_is_not_a_zero_score(tmp_path, monkeypatch):
    runtime, call = make_case(tmp_path, monkeypatch, source=b"def identity(x):\n    return x\n")
    row = finish(runtime, call, "from a import identity\ndef test_identity(): assert identity(1) == 1\n")
    assert row["subjects"][0]["coverage"]["rate"] == 1
    assert row["candidate_count"] == 0 and row["mutation_score"] is None


def test_unknown_or_unsupported_subject_is_not_assessed(tmp_path, monkeypatch):
    runtime, call = make_case(tmp_path, monkeypatch, source=b"value = 1\n")
    row = finish(runtime, call, "from a import value\ndef test_value(): assert value == 1\n")
    assert row["status"] == "not_assessed" and row["mutation_score"] is None


def test_assessment_failure_is_advisory(tmp_path, monkeypatch):
    runtime, call = make_case(tmp_path, monkeypatch)
    from agent.verification import test_quality
    def unavailable(*args, **kwargs):
        raise ValueError("test assessment budget exhausted")
    monkeypatch.setattr(test_quality, "assess_quality", unavailable)
    row = finish(runtime, call, STRONG)
    assert row["status"] == "not_assessed" and "budget exhausted" in row["reason"]


def test_host_can_disable_quality_without_weakening_base_gate(tmp_path, monkeypatch):
    runtime, call = make_case(tmp_path, monkeypatch)
    runtime.context["test_quality_enabled"] = False
    row = finish(runtime, call, STRONG)
    assert row["status"] == "not_assessed" and "disabled" in row["reason"]


def test_real_tool_call_node_preserves_quality_in_formal_trace(tmp_path, monkeypatch):
    import json
    from agent.create_agent import ToolCallNode
    from evals.metrics import MetricsCollector

    runtime, call = make_case(tmp_path, monkeypatch)
    assert not call("write", path="test_new.py", content=NARROW).is_error
    assert call("complete_task", step_id=0, artifacts=["test_new.py"]).metadata.get("step_receipt")
    collector = MetricsCollector()
    runtime.context["metrics_collector"] = collector
    collector.begin_step(0)
    terminal, _ = ToolCallNode(runtime.context).exec({"tool_calls": [{"id": "quality-trace", "type": "function",
        "function": {"name": "run_tests", "arguments": "{}"}}]})
    assert terminal == "goal_done"
    trace = json.loads(json.dumps(collector.trace))
    row = next(c for step in trace for c in step["tool_calls"] if c["name"] == "run_tests")
    assert row["test_quality"][0]["mutation_score"] == 0.5
    assert row["test_quality"][0]["mutants"][0]["status"] == "survived"
    assert row["test_quality_reused"] is False
    assert row["duration_ms"] >= row["test_quality_duration_ms"] > 0
    assert row["test_quality"] == runtime.goal.completion["verification"]["test_quality"]


@pytest.mark.parametrize("source,symbol,operator,before,after", [
    (b"def f(x):\n    return x >= 3 # keep\n", "f", "GtE", ">=", ">"),
    ("def f(价格):\r\n    return 价格 + 1 # 中文\r\n".encode(), "f", "Add", "+", "-"),
    (b"class A:\n    def f(self, x):\n        return 1 < x <= 4\n", "f", "LtE", "<=", "<"),
    (b"def f():\n    return True\n", "f", "BoolConstant", "True", "False"),
    (b"def f():\n    return 1\n", "f", "ReturnConstant", "1", "0"),
    (b"def f(a, b):\n    return a and b\n", "f", "And", "and", "or"),
])
def test_ast_mutation_is_single_source_token(source, symbol, operator, before, after):
    inventory = Inventory(source, symbol)
    candidate = next(c for c in inventory.candidates if c.operator == operator)
    assert candidate.before == before and candidate.after == after
    assert inventory.variant(candidate) == source.replace(before.encode(), after.encode(), 1)
