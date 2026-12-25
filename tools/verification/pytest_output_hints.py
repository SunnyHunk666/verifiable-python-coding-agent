"""Advisories for generated pytester tests. Only inspect public test source."""
import ast
from pathlib import Path
import re
from textwrap import dedent


_SUMMARY_FLAGS = {"XPASS": "X", "XFAIL": "x", "FAILED": "f"}
_LIMIT = 128 * 1024


def _method(node, name):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == name:
        return node.func.value
    return None


def _string(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _report_selection(call):
    # Decline ambiguous invocations (-o addopts=..., plugins, dynamic args, etc.).
    args = [_string(arg) for arg in call.args]
    if call.keywords or None in args:
        return None
    if len(args) >= 2 and args[-2] == "-r":
        args[-2:] = ["-r" + args[-1]]
    if not args or any(arg not in ("-q", "--quiet") for arg in args[:-1]):
        return None
    match = re.fullmatch(r"-r([xXfsSpPEFwNaA]{1,32})", args[-1])
    if match is None:
        return None
    flags = set()
    for char in match[1]:
        if char in "aA":
            flags.update(_SUMMARY_FLAGS.values())
        elif char == "N":
            flags.clear()
        else:
            flags.add("f" if char == "F" else char)
    return match[1], flags


def _example_reasons(previous, fixture):
    call = previous.value if isinstance(previous, ast.Expr) else None
    owner = _method(call, "makepyfile")
    if not isinstance(owner, ast.Name) or owner.id != fixture:
        return set()
    reasons = set()
    for arg in [*call.args, *(kw.value for kw in call.keywords)]:
        source = _string(arg)
        if source is None:
            continue
        try:
            tree = ast.parse(dedent(source))
        except (ValueError, SyntaxError, RecursionError):
            continue
        for node in ast.walk(tree):
            mark = _method(node, "xfail")
            if (isinstance(mark, ast.Attribute) and mark.attr == "mark"
                    and isinstance(mark.value, ast.Name) and mark.value.id == "pytest"):
                reasons.update(_string(kw.value) for kw in node.keywords if kw.arg == "reason")
    return {reason for reason in reasons if reason and "\n" not in reason}


def _pattern_hints(call, selection, reasons):
    if len(call.args) != 1 or not isinstance(call.args[0], (ast.List, ast.Tuple)):
        return
    chars, flags = selection
    patterns = call.args[0].elts
    for index, node in enumerate(patterns):
        pattern = _string(node) or ""
        match = re.match(r"^\**(XPASS|XFAIL|FAILED)(?=[ *])", pattern)
        if not match:
            continue
        status = match[1]
        flag = _SUMMARY_FLAGS[status]
        if flag not in flags:
            yield node.lineno, "report_flag", (
                f"The explicit -r{chars} selection omits '{flag}' for {status} short-summary details. "
                "If the task requires this line, verify the report options and its actual output.")
        elif status == "XPASS" and index + 1 < len(patterns):
            following = patterns[index + 1]
            if (_string(following) or "").strip("* ") in reasons:
                yield following.lineno, "separate_reason_line", (
                    "fnmatch_lines consumes a separate line for the xfail reason after the XPASS match. "
                    "Check whether the CLI contract requires two lines or permits the reason on the XPASS line.")


def _find_hints(tree):
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef) or not fn.name.startswith("test_"):
            continue
        fixtures = {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)} & {"pytester", "testdir"}
        for i, stmt in enumerate(fn.body):
            if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                continue
            owner = _method(stmt.value, "runpytest")
            if not isinstance(owner, ast.Name) or owner.id not in fixtures:
                continue
            selection = _report_selection(stmt.value)
            if selection is None:
                continue
            name = stmt.targets[0].id
            if i + 1 >= len(fn.body) or not isinstance(fn.body[i + 1], ast.Expr):
                continue
            checked = _method(fn.body[i + 1].value, "assert_outcomes")
            if not isinstance(checked, ast.Name) or checked.id != name:
                continue
            reasons = _example_reasons(fn.body[i - 1] if i else None, owner.id)
            for j in range(i + 2, len(fn.body)):
                assertion = fn.body[j]
                if isinstance(assertion, ast.Assert) and not any(isinstance(n, ast.NamedExpr) for n in ast.walk(assertion)):
                    continue
                call = assertion.value if isinstance(assertion, ast.Expr) else None
                stdout = _method(call, "fnmatch_lines")
                if not (isinstance(stdout, ast.Attribute) and stdout.attr == "stdout"
                        and isinstance(stdout.value, ast.Name) and stdout.value.id == name):
                    break
                yield from _pattern_hints(call, selection, reasons)


def output_hints(root, files):
    hints = []
    root = Path(root).resolve()
    for name in files:
        try:
            path = (root / name).resolve()
            relative = path.relative_to(root).as_posix()
            if path.suffix != ".py" or not path.is_file():
                continue
            with path.open("rb") as stream:
                source = stream.read(_LIMIT + 1)
            if len(source) > _LIMIT or b"fnmatch_lines" not in source:
                continue
            for line, code, message in _find_hints(ast.parse(source)):
                hints.append({"file": relative, "line": line, "code": code, "message": message})
                if len(hints) == 5:
                    return hints
        except (OSError, SyntaxError, ValueError, RuntimeError):
            continue
    return hints


def format_hints(hints):
    return "\n".join(["Review the stdout assertions below. Keep required CLI checks. For behavior-only requirements, "
                      "consider whether assert_outcomes already checks the reported behavior.",
                      *(f"{h['file']}:{h['line']} {h['message']}" for h in hints)])
