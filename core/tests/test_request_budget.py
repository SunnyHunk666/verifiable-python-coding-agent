import json
import time
from types import SimpleNamespace

import pytest

from core.llm_client import OpenAICompatProvider
from core.llm_config import ProviderConfig
from core.request_budget import RequestBudget, RequestBudgetExceeded, RequestDeadlineExceeded, request_budget, summarize_requests


@pytest.fixture
def bounded_provider(tmp_path, monkeypatch):
    provider = OpenAICompatProvider(ProviderConfig("test", "openai-compatible", "", "", ["primary", "backup"]))
    budget = RequestBudget(time.monotonic() + 30, tmp_path / "requests.jsonl", lambda: 2)
    monkeypatch.delenv("OPENCLAW_DISABLE_FALLBACK", raising=False)
    token = request_budget.set(budget)
    try:
        yield provider, budget
    finally:
        request_budget.reset(token)


def events(budget):
    return [json.loads(line) for line in budget.log_path.read_text(encoding="utf-8").splitlines()]


def test_public_commands_share_one_closeout_deadline(monkeypatch):
    from core import request_budget as module
    ticks = iter([10., 16., 18.])
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    assert module.closeout_command_timeout(45, None) == 45
    assert module.closeout_command_timeout(120, 20.5) == 10
    assert module.closeout_command_timeout(45, 20.5) == 4
    with pytest.raises(ValueError, match="Insufficient"):
        module.closeout_command_timeout(45, 20.5)


def test_attempt_deadlines_and_retry_events(bounded_provider, monkeypatch):
    provider, budget = bounded_provider
    monkeypatch.setattr(provider, "_should_retry", lambda exc: True)
    monkeypatch.setattr(provider, "_jitter", lambda *args: 0.0)
    timeouts = []

    def api(**kwargs):
        start = events(budget)[-1]
        assert start["event"] == "request_start" and start["step"] == 2
        assert kwargs["timeout"] == start["timeout_seconds"] <= 30
        timeouts.append(kwargs["timeout"])
        if len(timeouts) == 1:
            budget.deadline -= 10
            raise ConnectionError("private error detail")
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=22, completion_tokens=3))

    provider._call_with_model_fallback(api, lambda m: {"model": m, "messages": ["private prompt"]}, "primary")
    rows = events(budget)
    assert [r["event"] for r in rows] == ["request_start", "request_end", "retry_wait", "request_start", "request_end"]
    assert rows[3]["attempt"] == 2 and rows[-1]["input_tokens"] == 22 and rows[-1]["output_tokens"] == 3
    assert timeouts[1] < timeouts[0] - 9
    assert "private" not in budget.log_path.read_text(encoding="utf-8")
    assert not budget.usage_complete


def test_retry_and_fallback_stop_when_budget_cannot_fit_backoff(bounded_provider, monkeypatch):
    provider, budget = bounded_provider
    monkeypatch.setattr(provider, "_should_retry", lambda exc: True)
    monkeypatch.setattr(provider, "_jitter", lambda *args: 60)
    models = []

    def api(model, **kwargs):
        models.append(model)
        raise ConnectionError()

    with pytest.raises(RequestBudgetExceeded):
        provider._call_with_model_fallback(api, lambda m: {"model": m}, "primary")
    assert models == ["primary"]
    assert summarize_requests(budget.log_path)["budget_exhausted"]


def test_unfinished_request_visible_after_interruption(bounded_provider):
    provider, budget = bounded_provider

    def api(**kwargs):
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        provider._call_with_model_fallback(api, lambda m: {"model": m, "timeout": 2}, "primary")
    with budget.log_path.open("a", encoding="utf-8") as stream:
        stream.write("{")
    summary = summarize_requests(budget.log_path)
    assert summary["started"] == 1 and summary["ended"] == 0
    assert summary["first_request_end"] is None
    assert summary["in_flight"][0]["timeout_seconds"] == 2


def test_first_attempt_latency_includes_failed_attempt_before_retry(tmp_path):
    budget = RequestBudget(time.monotonic() + 60, tmp_path / "requests.jsonl", lambda: 0)
    for request_id, outcome, elapsed in ((1, "error", 12), (2, "success", 3)):
        budget.emit("request_start", request_id=request_id)
        budget.emit("request_end", request_id=request_id, outcome=outcome, elapsed_seconds=elapsed)
    summary = summarize_requests(budget.log_path)
    assert summary["first_request_end"]["outcome"] == "error"
    assert summary["first_request_end"]["elapsed_seconds"] == 12
    assert summary["completed_request_seconds"] == 15
    prefix = summarize_requests(budget.log_path, through_request=1)
    assert prefix["started"] == 1 and prefix["completed_request_seconds"] == 12 and prefix["succeeded"] == 0
    assert summary["succeeded"] == 1


def test_expired_budget_never_starts_model_request(bounded_provider):
    provider, budget = bounded_provider
    budget.deadline = time.monotonic() - 1
    with pytest.raises(RequestBudgetExceeded):
        provider._call_with_model_fallback(lambda **kw: pytest.fail("request started"),
                                           lambda m: {"model": m}, "primary")
    assert summarize_requests(budget.log_path)["started"] == 0


def test_transport_ignoring_sdk_timeout_is_abandoned_once(bounded_provider):
    from threading import Event
    provider, budget = bounded_provider
    entered, release, returned = Event(), Event(), Event()
    models = []

    def hung_api(model, **kwargs):
        models.append(model)
        entered.set()
        try:
            assert release.wait(10)
            return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=99, completion_tokens=99))
        finally:
            returned.set()

    start = time.monotonic()
    try:
        with pytest.raises(RequestDeadlineExceeded):
            provider._call_with_model_fallback(hung_api, lambda m: {"model": m, "timeout": .5}, "primary")
        assert entered.is_set() and not returned.is_set()
        assert time.monotonic() - start < 3
        assert models == ["primary"]  # no retry/fallback over an unconfirmed in-flight transport
        assert budget.exhausted and budget.transport_abandoned
        with pytest.raises(RequestBudgetExceeded):
            provider._call_with_model_fallback(hung_api, lambda m: {"model": m}, "primary")
        summary = summarize_requests(budget.log_path)
        assert summary["started"] == 1 and summary["abandoned_requests"] == 1
        assert summary["succeeded"] == 0 and not summary["usage_complete"]
        assert summary["first_request_end"]["transport_unconfirmed"] is True
        before = budget.log_path.read_bytes()
    finally:
        release.set()
        assert returned.wait(3)
    assert budget.log_path.read_bytes() == before  # a late reply cannot alter telemetry
