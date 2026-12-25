"""Public behavior examples for cleanup, subdomain routing, and stepwise execution."""
CLEANUP = "pytest-class-cleanup-v1"
SUBDOMAIN = "flask-nested-subdomain-v1"
STEPWISE = "pytest-stepwise-skip-v1"

CLEANUP_SOURCE = '''import unittest
from pathlib import Path

class MyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def cleanup():
            with Path("events").open("a") as out:
                out.write("cleanup\\n")
            raise AssertionError("public cleanup failure")
        cls.addClassCleanup(cleanup)

    def test_one(self):
        Path("events").write_text("body\\n")
'''

STEPWISE_SOURCE = '''def test_one():
    assert False

def test_two():
    assert False

def test_three():
    assert False
'''

PYTEST_DRIVER = '''
import json, os, sys, tempfile
from pathlib import Path
import pytest

os.chdir(tempfile.mkdtemp())
name = "test_example.py"
Path(name).write_text(sys.argv[1], encoding="utf-8")
collected, calls, failures = [], [], []
class Observe:
    def pytest_collection_finish(self, session):
        collected.extend(item.nodeid for item in session.items)
    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        report = (yield).get_result()
        if report.when == "call":
            calls.append([report.nodeid, report.outcome])
        if report.failed:
            info = call.excinfo
            kind = info.typename if info else "unknown"
            if info and isinstance(info.value, AssertionError) and str(info.value) == "public cleanup failure":
                kind = "public cleanup failure"
            failures.append([report.nodeid, report.when, kind])

code = pytest.main(["-q", "--tb=short", *sys.argv[2:], name], plugins=[Observe()])
events = Path("events")
print("OPENCLAW_PUBLIC_REPRO=" + json.dumps(dict(
    code=int(code), module=pytest.__file__, collected=collected, calls=calls, failures=failures,
    events=events.read_text().splitlines() if events.exists() else [])))
sys.exit(code)
'''

FLASK_SOURCE = '''from flask import Blueprint, Flask

app = Flask(__name__)
app.config["SERVER_NAME"] = "localhost:5000"
parent = Blueprint("parent", __name__)
child = Blueprint("child", __name__)

@app.route("/")
def index():
    return "index"

@parent.route("/")
def parent_index():
    return "parent"

@child.route("/child/")
def child_index():
    return "child"

parent.register_blueprint(child)
app.register_blueprint(parent, subdomain="api")
'''

FLASK_DRIVER = '''
import flask, json, sys
exec(sys.argv[1])
client = app.test_client()
routes = []
for host, path in (("localhost", "/"), ("api.localhost", "/"), ("api.localhost", "/child/")):
    response = client.get(path, base_url="http://" + host + ":5000")
    routes.append([response.status_code, response.get_data(as_text=True)[:50]])
print("OPENCLAW_PUBLIC_REPRO=" + json.dumps(dict(code=0, module=flask.__file__, routes=routes)))
'''

EXAMPLES = {CLEANUP: CLEANUP_SOURCE, STEPWISE: STEPWISE_SOURCE, SUBDOMAIN: FLASK_SOURCE}


def classify(profile, data):
    """Recognize only a demonstrated public bug or its expected behavior."""
    if profile == SUBDOMAIN:
        routes = data.get("routes", [])
        if (isinstance(routes, list) and len(routes) == 3 and routes[:2] == [[200, "index"], [200, "parent"]]
                and isinstance(routes[2], list) and len(routes[2]) == 2 and data["code"] == 0):
            if routes[2][0] == 404:
                return "reported_bug"
            if routes[2] == [200, "child"]:
                return "expected_behavior"
    elif profile == CLEANUP:
        node = "test_example.py::MyTest::test_one"
        if data.get("collected") == [node] and data.get("calls") in ([[node, "passed"]], [[node, "failed"]]):
            if data["code"] == 0 and data.get("failures") == []:
                if data.get("events") == ["body"]:
                    return "reported_bug"
                if data.get("events") == ["body", "cleanup"]:
                    return "cleanup_error_unreported"
            if (data["code"] == 1 and data.get("events") == ["body", "cleanup"] and data.get("failures") in
                    ([[node, "teardown", "public cleanup failure"]], [[node, "call", "public cleanup failure"]])):
                return "expected_behavior"
    elif profile == STEPWISE:
        nodes = ["test_example.py::test_" + name for name in ("one", "two", "three")]
        if data.get("collected") == nodes:
            for count, status in ((2, "expected_behavior"), (3, "reported_bug")):
                if (data["code"] in (1, 2) and data.get("calls") == [[n, "failed"] for n in nodes[:count]]
                        and data.get("failures") == [[n, "call", "AssertionError"] for n in nodes[:count]]):
                    return status
    return "unexpected_behavior"
