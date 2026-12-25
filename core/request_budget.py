"""Optional per-task deadline and durable model request events."""
from contextvars import ContextVar
import json
import os
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
import time


class RequestBudgetExceeded(TimeoutError):
    pass


class RequestDeadlineExceeded(RequestBudgetExceeded):
    """The caller stopped waiting; cancellation of the transport is unconfirmed."""


request_budget = ContextVar("request_budget", default=None)


def closeout_command_timeout(limit, deadline):
    """Cap each command against the same monotonic deadline, including time spent on prior commands."""
    if deadline is None:
        return limit
    seconds = min(limit, int(deadline - time.monotonic()))
    if seconds < 3:  # The Docker runner needs two seconds for process cleanup.
        raise ValueError("Insufficient remaining time to start a closeout command")
    return seconds


class RequestBudget:
    def __init__(self, deadline: float | None, log_path: Path, step):
        self.deadline = float("inf") if deadline is None else deadline
        self.log_path = log_path
        self.step = step
        self.next_id = 0
        self.exhausted = False
        self.transport_abandoned = False
        self.usage_complete = True
        self.phase = "execution"

    def emit(self, event, **fields):
        row = {"event": event, "time_unix": time.time(), "step": self.step(), "phase": self.phase, **fields}
        with self.log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def remaining(self, needed=0.0):
        remaining = self.deadline - time.monotonic()
        if self.transport_abandoned or remaining <= needed:
            self.exhausted = True
            self.emit("budget_exhausted", remaining_seconds=max(0.0, remaining), needed_seconds=needed)
            raise RequestBudgetExceeded("insufficient task budget for model request or backoff")
        return remaining

    def _bounded_transport(self, fn, kwargs, deadline):
        # SDK timeouts can bound individual network operations rather than
        # total wall time. Only the transport runs off-thread: no Agent state,
        # tool execution, retries, telemetry or completion are delegated.
        result = Queue(maxsize=1)

        def transport():
            try:
                value = fn(**kwargs)
            except BaseException as exc:
                result.put((False, exc, time.monotonic()))
            else:
                result.put((True, value, time.monotonic()))

        Thread(target=transport, name="model-transport", daemon=True).start()
        try:
            ok, value, finished = result.get(timeout=max(0, deadline - time.monotonic()))
        except Empty:
            raise RequestDeadlineExceeded("model transport exceeded its wall-clock deadline") from None
        if finished > deadline or time.monotonic() > deadline:
            raise RequestDeadlineExceeded("model reply arrived after its wall-clock deadline")
        if not ok:
            raise value
        return value

    def call(self, fn, kwargs, provider, attempt, configured_timeout):
        remaining = self.remaining(0.25)
        timeout = min(configured_timeout, remaining)
        self.next_id += 1
        request_id = self.next_id
        started = time.monotonic()
        self.emit("request_start", request_id=request_id, provider=provider, model=kwargs["model"],
                  attempt=attempt, remaining_seconds=remaining if remaining != float("inf") else None, timeout_seconds=timeout)
        try:
            arguments = {**kwargs, "timeout": timeout}
            response = (self._bounded_transport(fn, arguments, min(self.deadline, started + timeout))
                        if self.deadline != float("inf") else fn(**arguments))
        except RequestDeadlineExceeded as exc:
            self.usage_complete = False
            # Do not issue another attempt/fallback while an abandoned SDK
            # call may still be active. Late responses never reach the agent.
            self.transport_abandoned = self.exhausted = True
            self.emit("request_end", request_id=request_id, outcome="abandoned", error_type=type(exc).__name__,
                      transport_unconfirmed=True, elapsed_seconds=time.monotonic() - started)
            self.emit("budget_exhausted", remaining_seconds=max(0.0, self.deadline - time.monotonic()),
                      needed_seconds=0, reason="transport_deadline")
            raise
        except Exception as exc:
            self.usage_complete = False
            self.emit("request_end", request_id=request_id, outcome="error", error_type=type(exc).__name__,
                      elapsed_seconds=time.monotonic() - started)
            raise
        usage = getattr(response, "usage", None)
        input_tokens = getattr(usage, "prompt_tokens", getattr(usage, "input_tokens", None))
        output_tokens = getattr(usage, "completion_tokens", getattr(usage, "output_tokens", None))
        if input_tokens is None or output_tokens is None:
            self.usage_complete = False
        from core.llm_client import _cache_usage_fields
        cache = _cache_usage_fields(usage)
        # The compatibility helper historically defaults unknown misses to zero;
        # only use a denominator that can actually be established.
        if cache.get("cache_hit_tokens") is not None and getattr(usage, "prompt_cache_miss_tokens", None) is None:
            prompt_details = getattr(usage, "prompt_tokens_details", None)
            if getattr(prompt_details, "cached_tokens", None) is not None and input_tokens is not None:
                cache["cache_miss_tokens"] = input_tokens - cache["cache_hit_tokens"]
            else:
                cache.pop("cache_miss_tokens", None)
        details = getattr(usage, "input_tokens_details", None)
        hit = getattr(details, "cached_tokens", None)
        if hit is not None and input_tokens is not None:
            cache = {"cache_hit_tokens": hit, "cache_miss_tokens": input_tokens - hit}
        self.emit("request_end", request_id=request_id, outcome="success", elapsed_seconds=time.monotonic() - started,
                  input_tokens=input_tokens, output_tokens=output_tokens, **cache)
        return response


def summarize_requests(path: Path, *, through_request: int | None = None):
    """Summarize physical attempts and caller wait; abandoned is not a confirmed transport end."""
    from collections import Counter
    from statistics import median
    import math
    if not path.is_file():
        return None
    active, routes, phases = {}, set(), {}
    requests = ended = succeeded = retries = abandoned = 0
    elapsed = 0.0
    exhausted = False
    last = first_end = last_end = None
    durations, errors = [], Counter()
    inputs = outputs = hit = miss = usage_calls = cache_calls = 0
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if through_request is not None and row.get("request_id", 0) > through_request:
                break
            last = row
            phase = row.get("phase", "unknown")
            part = phases.setdefault(phase, {"started": 0, "ended": 0, "succeeded": 0,
                "input_tokens": 0, "output_tokens": 0, "usage_calls": 0, "seconds": 0.0})
            if row["event"] == "request_start":
                requests += 1
                part["started"] += 1
                retries += row.get("attempt", 1) > 1
                routes.add((row.get("provider", ""), row.get("model", "")))
                active[row["request_id"]] = row
            elif row["event"] == "request_end":
                last_end = row
                ended += 1
                part["ended"] += 1
                ok = row.get("outcome") == "success"
                abandoned += row.get("outcome") == "abandoned"
                succeeded += ok
                part["succeeded"] += ok
                duration = row["elapsed_seconds"]
                durations.append(duration)
                elapsed += duration
                part["seconds"] += duration
                if not ok:
                    errors[row.get("error_type", "unknown")] += 1
                i, o = row.get("input_tokens"), row.get("output_tokens")
                if type(i) is int and type(o) is int:
                    inputs += i; outputs += o; usage_calls += 1
                    part["input_tokens"] += i; part["output_tokens"] += o; part["usage_calls"] += 1
                h, m = row.get("cache_hit_tokens"), row.get("cache_miss_tokens")
                if type(h) is int and type(m) is int:
                    hit += h; miss += m; cache_calls += 1
                if row["request_id"] == 1:
                    first_end = row
                active.pop(row["request_id"], None)
            elif row["event"] == "phase_end":
                part["wall_seconds"] = row.get("elapsed_seconds")
            elif row["event"] == "budget_exhausted":
                exhausted = True
    return {"started": requests, "ended": ended, "succeeded": succeeded, "completed_request_seconds": elapsed,
            "abandoned_requests": abandoned,
            "first_request_end": first_end, "last_request_end": last_end,
            "transport_ends_confirmed": ended - abandoned,
            "routes": [list(route) for route in sorted(routes)],
            "in_flight": list(active.values()), "budget_exhausted": exhausted, "last_event": last,
            "phase_metrics": phases, "retry_requests": retries, "errors": dict(errors),
            "request_durations_seconds": durations,
            "p50_seconds": median(durations) if durations else None,
            "p95_seconds": sorted(durations)[math.ceil(.95 * len(durations))-1] if durations else None,
            "input_tokens": inputs, "output_tokens": outputs, "usage_observed_requests": usage_calls,
            "usage_complete": requests == usage_calls, "cache_reported_requests": cache_calls,
            "cache_hit_tokens": hit, "cache_miss_tokens": miss,
            "cache_hit_rate": hit / (hit + miss) if hit + miss else None}
