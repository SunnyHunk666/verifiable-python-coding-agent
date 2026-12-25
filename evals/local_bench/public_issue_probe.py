"""Public issue examples. Executed inside the selected revision's offline container."""
import html
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import warnings


EXPECTED = "expected_behavior"
BUG = "reported_bug"
OTHER = "unexpected_behavior"
UNKNOWN = "insufficient_fixture"


def write(name, source):
    Path(name).write_text(source, encoding="utf-8")


def cli(module, *args):
    p = subprocess.run([sys.executable, "-m", module, *args], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=35)
    return p.returncode, p.stdout


def captured(fn):
    try:
        return {"value": fn()}
    except Exception as exc:
        return {"error": type(exc).__name__, "message": str(exc)[:450]}


def response_reads():
    from requests import Response
    from urllib3.exceptions import ProtocolError

    class Broken:
        spent = False

        def stream(self, *args, **kwargs):
            if self.spent:
                return
            self.spent = True
            yield b"partial"
            raise ProtocolError("interrupted")

    response = Response()
    response.status_code = 200
    response.raw = Broken()
    first, second = (captured(lambda: repr(response.content)) for _ in range(2))
    if first.get("error") != "ChunkedEncodingError":
        return OTHER, [first, second]
    status = EXPECTED if "error" in second else BUG if second.get("value") == "b''" else OTHER
    return status, [first, second]


def pytester_result(source, args):
    from _pytest.pytester import RunResult
    write("test_sample.py", source)
    code, output = cli("pytest", "-q", *args)
    if code:
        raise RuntimeError(output[-450:])
    return RunResult(code, output.splitlines(), [], 0.1), output.splitlines()[-1]


def warning_count():
    result, summary = pytester_result("import warnings\ndef test_one(): warnings.warn('public sample')", [])
    def check(method, key, count):
        return captured(lambda: getattr(result, method)(**{key: count}))
    literal = [check("assert_warnings", "count", n) for n in (1, 2)]
    alternative = [check("assert_outcomes", "warnings", n) for n in (1, 2)]
    combined = [captured(lambda: result.assert_outcomes(passed=1, warnings=n)) for n in (1, 2)]
    if "1 passed" not in summary or "1 warning" not in summary:
        status = OTHER
    elif "value" in literal[0] and literal[1].get("error") == "AssertionError":
        status = EXPECTED
    else:
        status = BUG if literal[0].get("error") == "AttributeError" else OTHER
    return status, {"summary": summary, "assert_warnings": literal, "assert_outcomes_only_warnings": alternative,
                    "assert_outcomes_with_passed": combined}


def module_skip():
    write("test_sample.py", "import pytest\npytest.skip('cannot import on this platform')\nimport unavailable_for_test\n")
    rc, out = cli("pytest", "-q")
    write("test_sample.py", "import pytest\npytest.skip_module('cannot import')\nimport unavailable_for_test\n")
    alt_rc, alt = cli("pytest", "-q", "-rs")
    observations = {"diagnostic": out[-750:], "alternative": alt[-550:]}
    if alt_rc == 5 and "1 skipped" in alt and "cannot import" in alt:
        return EXPECTED, observations
    if rc != 2 or "pytest.skip" not in out:
        return OTHER, observations
    return (EXPECTED if re.search(r"allow_module_level\s*=\s*True", out) else BUG), observations


def axes_labels():
    import matplotlib.pyplot as plt
    import pandas as pd
    from seaborn import objects as so
    columns = ["displacement", "weight", "horsepower", "cylinders"]
    frame = pd.DataFrame({c: [1, 2, 3] for c in ["mpg", *columns]})
    fig = plt.figure()
    so.Plot(frame, y="mpg").pair(columns, wrap=2).on(fig).plot()
    axes = sorted(fig.axes, key=lambda ax: (-round(ax.get_position().y0, 3), ax.get_position().x0))
    labels = [(ax.get_xlabel(), ax.xaxis.label.get_visible()) for ax in axes]
    if len(labels) != 4:
        return OTHER, labels
    return (EXPECTED if labels[:2] == [(c, True) for c in columns[:2]] else BUG), labels


def blueprint():
    from flask import Flask, Blueprint, url_for
    def routes(named):
        app = Flask(__name__)
        bp = Blueprint("foo", __name__)
        @bp.route("/")
        def func():
            return url_for(".func")
        for prefix in ("foo", "bar"):
            app.register_blueprint(bp, url_prefix="/" + prefix, **({"name": prefix} if named else {}))
        with app.test_client() as client:
            return [client.get(p).get_data(as_text=True) for p in ("/foo/", "/bar/")]
    plain, named = (captured(lambda: routes(n)) for n in (False, True))
    paths = plain.get("value")
    status = EXPECTED if paths == ["/foo/", "/bar/"] else BUG if paths == ["/foo/", "/foo/"] else OTHER
    return status, {"as_reported": plain, "explicit_names": named}


def multiindex():
    import pandas as pd
    import xarray as xr
    index = pd.MultiIndex.from_product([[1, 2], ["a", "b"]], names=("level1", "level2"))
    index.name = "dim"
    ds = xr.Dataset({"var": xr.DataArray(1, coords=[index])})
    new = xr.concat([ds], dim="newdim")
    results = [captured(lambda: xr.Dataset(new).identical(new)),
               captured(lambda: new.reindex_like(new).identical(new))]
    if all(r == {"value": True} for r in results):
        return EXPECTED, results
    conflicts = [r.get("error") == "ValueError" and "index" in r.get("message", "").lower() for r in results]
    return (BUG if all(conflicts) else OTHER), results


def checker_order():
    from pylint.checkers import BaseChecker
    return "structural_observation", {"defines_gt": "__gt__" in vars(BaseChecker),
                                      "limit": "The issue also permits retaining a needed comparison with a test."}


def hook_warning():
    from _pytest.config import PytestPluginManager
    write("public_plugin.py", "def pytest_configure(config): pass\npytest_configure.trylast = True\n")
    manager = PytestPluginManager()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        manager.register(importlib.import_module("public_plugin"), "public_plugin")
    messages = [{"file": w.filename, "message": str(w.message)} for w in caught if "old-style" in str(w.message)]
    if not messages:
        return OTHER, {"warnings": [str(w.message) for w in caught]}
    located = any("public_plugin" in w["message"] or "public_plugin" in w["file"] for w in messages)
    return (EXPECTED if located else BUG), messages


def inherited_marks():
    write("pytest.ini", "[pytest]\nmarkers =\n    foo\n    bar\n")
    write("test_sample.py", """import pytest
@pytest.mark.foo
class Foo: pass
@pytest.mark.bar
class Bar: pass
class TestDings(Foo, Bar):
    def test_dings(self, request):
        print("MARKS=" + ",".join(sorted(m.name for m in request.node.iter_markers())))
""")
    rc, out = cli("pytest", "-q", "-s")
    m = re.search(r"MARKS=([a-z,]+)", out)
    if rc or not m:
        return OTHER, out[-500:]
    names = set(m[1].split(","))
    return (EXPECTED if names == {"foo", "bar"} else BUG), sorted(names)


def skipped_name():
    write("conftest.py", "import pytest\n@pytest.fixture\ndef bar(): pytest.skip('Skipping')\n")
    write("test_sample.py", "def test_0(bar): assert 0\n")
    rc, out = cli("pytest", "-q", "-rs")
    lines = [s for s in out.splitlines() if s.startswith("SKIPPED") and "Skipping" in s]
    if rc or len(lines) != 1:
        return OTHER, out[-500:]
    if "test_0" in lines[0]:
        status = EXPECTED
    elif "test_sample.py:1" in lines[0]:
        status = "points_to_test_source"
    else:
        status = BUG if "conftest.py" in lines[0] else OTHER
    return status, lines


def approx_zero():
    rows = []
    for a, b in (("{'foo':42.0}", "{'foo':0.0}"), ("[42.0]", "[0.0]")):
        write("test_sample.py", f"import pytest\ndef test_diff(): assert {a} == pytest.approx({b})\n")
        rc, out = cli("pytest", "-q", "--color=no")
        relative = re.search(r"Max relative difference:\s*(\S+)", out)
        absolute = re.search(r"Max absolute difference:\s*(\S+)", out)
        rows.append({"exit": rc, "relative": relative[1] if relative else None,
                     "absolute": absolute[1] if absolute else None,
                     "zero_division": "ZeroDivisionError" in out, "output": out[-850:]})
    mapping, sequence = rows
    if any(r["exit"] != 1 for r in rows) or not sequence["relative"]:
        return OTHER, rows
    if mapping["zero_division"]:
        status = BUG
    elif mapping["absolute"] == sequence["absolute"] == "42.0" and mapping["relative"] is not None:
        status = EXPECTED
    else:
        status = OTHER
    return status, rows


def terminal_encoding():
    from _pytest._io import TerminalWriter
    raw = io.BytesIO()
    writer = TerminalWriter(file=io.TextIOWrapper(raw, encoding="cp1252", write_through=True))
    result = captured(lambda: writer.write("case \U0001f300"))
    data = raw.getvalue().decode("cp1252")
    if result.get("error") == "UnicodeEncodeError":
        status = BUG
    else:
        status = EXPECTED if data.startswith("case ") and data[5:] else OTHER
    return status, {"write": result, "bytes_rendered": data, "encoding": "cp1252"}


def regex_hint():
    import pytest
    msg = "Length of values (29) does not match length of index (30)"
    def check():
        with pytest.raises(ValueError, match=msg):
            raise ValueError(msg)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = captured(check)
    text = result.get("message", "") + " ".join(str(w.message) for w in caught)
    if result.get("error") != "AssertionError":
        return OTHER, text
    return (EXPECTED if re.search(r"escap|parenthes|literal", text, re.I) else BUG), text


def windows_cleanup():
    return UNKNOWN, {"os": sys.platform, "requires": "Intermittent Windows previous-session cleanup with WinError 5"}


def pylint_collection():
    if not importlib.util.find_spec("pylint"):
        return UNKNOWN, "Pylint 2.4.4 unavailable in the archived pytest container"
    import astroid
    import pylint
    if (pylint.__version__, astroid.__version__) != ("2.4.4", "2.3.3"):
        return UNKNOWN, {"pylint_version": pylint.__version__, "astroid_version": astroid.__version__}
    write("collector.py", "import pytest\nclass YamlFile(pytest.File):\n    def collect(self): return []\n")
    rc, out = cli("pylint", "--disable=all", "--enable=abstract-method", "collector.py")
    return (BUG if "W0223" in out else EXPECTED if rc == 0 else OTHER), out[-600:]


def fixture_mark():
    write("pytest.ini", "[pytest]\nmarkers =\n    foo\n")
    rows = []
    for decorators in ("@pytest.fixture\n@pytest.mark.foo", "@pytest.mark.foo\n@pytest.fixture"):
        write("test_sample.py", f"import pytest\n{decorators}\ndef value(): return 1\ndef test_one(value): assert value == 1\n")
        rc, out = cli("pytest", "-q")
        lines = [s.strip() for s in out.splitlines() if "mark" in s.lower() and "fixture" in s.lower()]
        rows.append({"exit": rc, "diagnostics": lines, "passed": "1 passed" in out})
    if all(r["exit"] and r["diagnostics"] for r in rows):
        return EXPECTED, rows
    if all(r["passed"] and not r["diagnostics"] for r in rows):
        return BUG, rows
    return OTHER, rows


def deselected():
    result, summary = pytester_result("def test_keep_a(): pass\ndef test_keep_b(): pass\ndef test_drop(): pass\n", ["-k", "keep"])
    checks = [captured(lambda: result.assert_outcomes(passed=n)) for n in (2, 3)]
    if "2 passed" not in summary or "1 deselected" not in summary:
        return OTHER, summary
    status = EXPECTED if "value" in checks[0] and checks[1].get("error") == "AssertionError" else BUG if checks[0].get("error") == "AssertionError" else OTHER
    return status, {"summary": summary, "checks": checks}


def empty_tuple():
    import pytest
    # Invalid arguments should be diagnosed even without entering the context.
    def construct(fn):
        fn(())
        return "accepted"
    rows = {fn.__name__: captured(lambda: construct(fn)) for fn in (pytest.raises, pytest.warns)}
    write("test_sample.py", "import pytest\n@pytest.mark.xfail(raises=())\ndef test_bad(): raise ValueError('sample')\n")
    rc, out = cli("pytest", "-q")
    messages = [s for s in out.splitlines() if re.match(r"^E\s+\w*Error:", s)]
    diagnostic = any(re.search(r"empty tuple|cannot be empty|no exception can match|got .?\(\)", s, re.I)
                     for s in messages)
    rows["xfail"] = {"exit": rc, "diagnostic": diagnostic, "output": out[-500:]}
    constructors = [rows["raises"], rows["warns"]]
    if all(r.get("value") == "accepted" for r in constructors) and not diagnostic and "ValueError: sample" in out:
        return BUG, rows
    if all("error" in r and re.search(r"empty|\(\)", r["message"]) for r in constructors) and diagnostic:
        return EXPECTED, rows
    return OTHER, rows


def included_source():
    write("conf.py", """project = 'public'
def setup(app):
    def subst(app, docname, source):
        source[0] = source[0].replace('&REPLACE_ME;', 'REPLACED')
    app.connect('source-read', subst)
""")
    write("index.rst", "This is a test\n==============\n\n.. include:: something-to-include.rst\n\n&REPLACE_ME;\n")
    write("something-to-include.rst", "Testing\n=======\n\n&REPLACE_ME;\n")
    rc, out = cli("sphinx", "-b", "html", ".", "_build")
    if rc:
        return OTHER, out[-500:]
    page = html.unescape(Path("_build/index.html").read_text(encoding="utf-8"))
    counts = (page.count("<p>REPLACED</p>"), page.count("<p>&REPLACE_ME;</p>"))
    return (EXPECTED if counts == (2, 0) else BUG if counts == (1, 1) else OTHER), counts


def autodoc_build(module, instructions, config):
    write("example.py", module)
    write("conf.py", "import sys, os\nsys.path.insert(0, os.path.abspath('.'))\n"
          "extensions = ['sphinx.ext.autodoc']\nproject = 'public'\n" + config)
    write("index.rst", "Sample\n======\n\n" + instructions)
    rc, out = cli("sphinx", "-a", "-E", "-n", "-W", "--keep-going", "-b", "html", ".", "_build")
    path = Path("_build/index.html")
    return rc, out, path.read_text(encoding="utf-8") if path.exists() else ""


def overload_docstring():
    module = '''from typing import overload
class Sample:
    """Sample(value)

    A public constructor.
    """
    @overload
    def __init__(self, value: int) -> None: ...
    @overload
    def __init__(self, value: str) -> None: ...
    def __init__(self, value):
        self.value = value
'''
    rc, out, page = autodoc_build(module, ".. autoclass:: example.Sample\n", "")
    signatures = [html.unescape(re.sub("<[^>]+>", "", s)).strip()
                  for s in re.findall(r"<dt\b[^>]*>.*?</dt>", page, re.S)]
    # A simple synthetic project can confirm a failure but cannot replace the linked project.
    sample = [s for s in signatures if "Sample" in s]
    details = {"scope": "local overloaded constructor and class docstring", "exit": rc,
               "signatures": sample, "diagnostics": out[-400:]}
    if rc or not sample:
        return OTHER, details
    return (BUG if any(re.search(r"(?:→|->)\s*None", s) for s in sample) else "symptom_absent_in_proxy"), details


def typehint_target():
    module = '''from enum import Enum
class ReadingStatus(Enum):
    READ = 1
class Client:
    def follow(self, value: ReadingStatus) -> ReadingStatus:
        """Record status."""
        return value
'''
    instructions = ".. autoclass:: example.ReadingStatus\n\n.. autoclass:: example.Client\n   :members:\n"
    rc, out, page = autodoc_build(module, instructions, "autodoc_typehints = 'both'\n")
    errors = [s for s in out.splitlines() if "WARNING:" in s]
    links = page.count('href="#example.ReadingStatus"')
    details = {"scope": "local documented enum, no Hondana inventories", "exit": rc,
               "warnings": errors[:6], "enum_links_including_permalink": links}
    if any("reference target not found" in s and "ReadingStatus" in s for s in errors):
        return BUG, details
    return ("symptom_absent_in_proxy" if rc == 0 and links > 1 else OTHER), details


PROBES = {
    "5087": response_reads, "8952": warning_count, "8906": module_skip, "2979": axes_labels,
    "4074": blueprint, "6889": multiindex, "6059": checker_order, "10343": hook_warning,
    "10356": inherited_marks, "10482": skipped_name, "10624": approx_zero, "7481": terminal_encoding,
    "7499": regex_hint, "7500": windows_cleanup, "7648": pylint_collection, "8428": fixture_mark,
    "9475": deselected, "9911": empty_tuple, "11510": included_source,
    "10320": overload_docstring, "10353": typehint_target,
}


if __name__ == "__main__":
    case = sys.argv[1]
    package = case.split("__")[1].rsplit("-", 1)[0]
    os.chdir(tempfile.mkdtemp())
    try:
        path = Path(importlib.import_module(package).__file__).resolve()
        if not path.is_relative_to("/workspace"):
            raise ValueError(f"Unexpected import: {path}")
        status, detail = PROBES[case.rsplit("-", 1)[1]]()
    except Exception as exc:
        status, detail = "unusable_execution", f"{type(exc).__name__}: {exc}"
    print("PUBLIC_RESULT=" + json.dumps({"status": status, "observed": detail}))
