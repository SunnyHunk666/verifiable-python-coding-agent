"""Standalone pytest hooks. Also runs inside the project's Python interpreter."""
import json
from pathlib import Path
import sys
import pytest


class Evidence:
    def __init__(self, root, *, failure_locations=False):
        self.root = root
        self.failure_locations = failure_locations
        self.items = {}
        self.collection_errors = []

    def pytest_collection_finish(self, session):
        self.items = {}
        for item in session.items:
            path = Path(getattr(item, "path", None) or item.fspath)
            try:
                path = path.relative_to(self.root)
            except ValueError:
                pass  # A plugin can collect external files. Keep their absolute paths distinct.
            self.items[item.nodeid] = {
                "nodeid": item.nodeid, "file": path.as_posix(), "phases": {},
            }

    def pytest_collectreport(self, report):
        if report.failed:
            self.collection_errors.append(report.nodeid)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        result = yield
        report = result.get_result()
        if call.when == "call" and report.failed and call.excinfo is not None:
            report.openclaw_failure_kind = (
                "assertion" if isinstance(call.excinfo.value, (AssertionError, pytest.fail.Exception)) else "exception"
            )
        if self.failure_locations and report.failed and call.excinfo is not None:
            # Keep the submitted test's call site even when a pytest helper raises elsewhere.
            test_file = Path(getattr(item, "path", None) or item.fspath)
            entry = next((e for e in reversed(call.excinfo.traceback) if Path(e.path) == test_file), None)
            crash = getattr(report.longrepr, "reprcrash", None)
            if entry is not None or crash is not None:
                path, line = (test_file, entry.lineno + 1) if entry is not None else (Path(crash.path), crash.lineno)
                if path.is_absolute() and self.root in path.parents:
                    path = path.relative_to(self.root)
                report.openclaw_location = {"file": path.as_posix(), "line": line}

    def pytest_runtest_logreport(self, report):
        item = self.items.get(report.nodeid)
        if item is not None:
            if (report.when == "call" and report.failed
                    and isinstance(report.longrepr, str) and report.longrepr.startswith("[XPASS(strict)]")):
                item["strict_xpass"] = True
            if hasattr(report, "openclaw_location"):
                item.setdefault("failure_locations", {})[report.when] = report.openclaw_location
            if hasattr(report, "openclaw_failure_kind"):
                item["failure_kind"] = report.openclaw_failure_kind
            item["phases"][report.when] = {
                "outcome": report.outcome, "xfail": hasattr(report, "wasxfail"),
            }


def observe(marker, arguments, behavior_observer=None, *, failure_locations=False):
    import pytest

    observer = Evidence(Path.cwd(), failure_locations=failure_locations)
    plugins = [observer]
    if behavior_observer:
        plugins.append(behavior_observer(observer))
    code = pytest.main(arguments, plugins=plugins)
    print(marker + json.dumps({"items": list(observer.items.values()),
                               "collection_errors": observer.collection_errors}))
    return code
