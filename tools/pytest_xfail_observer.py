"""Optional public observer for in-process pytester dynamic-xfail scenarios."""
import inspect
from pathlib import Path
import sys
from unittest.mock import patch

import pytest


class InnerXfailRun:
    def __init__(self):
        self.scenarios = {}
        self.events = {}
        self.static = set()
        self.setup_mark = set()
        self.invalid = False

    def pytest_collection_finish(self, session):
        for item in session.items:
            self.scenarios[item.nodeid] = None
            if item.get_closest_marker("xfail") is not None:
                self.static.add(item.nodeid)

    def pytest_collectreport(self, report):
        self.invalid |= report.failed

    def pytest_runtest_logreport(self, report):
        if report.when in ("setup", "teardown") and not report.passed:
            self.invalid = True

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        marks = list(item.iter_markers("xfail"))
        if call.when == "setup" and marks:
            self.setup_mark.add(item.nodeid)
        if (call.when == "call" and len(marks) == 1 and item.nodeid not in self.static
                and not item.config.option.runxfail):
            kind = self.classify(item, marks[0], call.excinfo)
            self.scenarios[item.nodeid] = kind
            raises = marks[0].kwargs.get("raises")
            self.events[item.nodeid] = {"phase": "setup" if item.nodeid in self.setup_mark else "call",
                                        "case": kind, "raised": call.excinfo.typename if call.excinfo else None,
                                        "raises_filter": (f"{raises.__module__}.{raises.__qualname__}"
                                                          if isinstance(raises, type) else None)}
        yield

    def classify(self, item, mark, excinfo):
        if mark.args or mark.kwargs.keys() - {"reason", "strict", "raises"}:
            return None
        error = excinfo.value if excinfo else None
        if error is not None and not isinstance(error, Exception):
            return None
        raises = mark.kwargs.get("raises")
        if item.nodeid in self.setup_mark:
            if error is not None and raises is None:
                return "fixture_xfail"
        elif raises is not None:
            if error is not None and isinstance(raises, type) and issubclass(raises, Exception):
                return "matching_error" if isinstance(error, raises) else "other_error"
        elif error is not None:
            return "call_xfail"
        else:
            return "strict_xpass" if mark.kwargs.get("strict", item.config.getini("xfail_strict")) else "call_xpass"
        return None

    def checked_behavior(self, counts):
        if self.invalid:
            return None
        cases = list(self.scenarios.values())
        expected = {"fixture_xfail": {"xfailed": 1}, "call_xfail": {"xfailed": 1},
                    "strict_xpass": {"failed": 1}, "call_xpass": {"xpassed": 1}}
        if len(cases) == 1 and cases[0] in expected and counts == expected[cases[0]]:
            return cases[0]
        if (len(cases) == 2 and set(cases) == {"matching_error", "other_error"}
                and len({e["raises_filter"] for e in self.events.values()}) == 1
                and counts == {"failed": 1, "xfailed": 1}):
            return "raises_filter"
        return None


class XfailBehaviorObserver:
    def __init__(self, evidence):
        self.evidence = evidence
        self.runs = {}

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        runs = self.runs[item.nodeid] = []
        fixture = item.funcargs.get("pytester") or item.funcargs.get("testdir")
        original = getattr(fixture, "runpytest_inprocess", None)
        if original is None:
            yield
            return

        def run(*args, **kwargs):
            probe = InnerXfailRun()
            checks = []
            runs.append(checks)
            kwargs["plugins"] = [*kwargs.get("plugins", ()), probe]
            result = original(*args, **kwargs)
            if result.ret not in (0, 1):
                return result
            check = result.assert_outcomes

            def assert_outcomes(*values, **named):
                arguments = inspect.signature(check).bind(*values, **named).arguments
                behavior = probe.checked_behavior({k: v for k, v in arguments.items() if v})
                if behavior is None:
                    return check(*values, **named)
                caller = sys._getframe(1)
                path = Path(caller.f_code.co_filename)
                if not path.is_absolute() or self.evidence.root not in path.parents:
                    return check(*values, **named)
                witness = {"behavior": behavior, "file": path.relative_to(self.evidence.root).as_posix(),
                           "line": caller.f_lineno, "inner_events": probe.events, "counts": dict(arguments)}
                try:
                    value = check(*values, **named)
                except AssertionError as exc:
                    checks.append((witness, exc))
                    raise
                checks.append((witness, None))
                return value

            result.assert_outcomes = assert_outcomes
            return result

        subprocess_run = getattr(fixture, "runpytest_subprocess", None)
        if subprocess_run is None:
            yield
            return

        def unobserved_subprocess(*args, **kwargs):
            runs.append([])
            return subprocess_run(*args, **kwargs)

        with patch.object(fixture, "runpytest_inprocess", run), patch.object(fixture, "runpytest_subprocess", unobserved_subprocess):
            yield

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        yield
        if call.when == "call":
            runs = self.runs.pop(item.nodeid, [])
            error = call.excinfo.value if call.excinfo else None
            confirmed = [[{**w, "assertion": "passed" if exc is None else "failed"} for w, exc in checks
                          if exc is None or exc is error] for checks in runs]
            self.evidence.items[item.nodeid]["behavior_review"] = {
                "witnesses": [w for group in confirmed for w in group],
                "complete": bool(confirmed) and all(confirmed),
            }
