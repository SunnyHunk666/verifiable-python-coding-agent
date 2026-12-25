"""Spec arithmetic and disposable Python checks. Checks are trusted code, not an OS sandbox."""
from __future__ import annotations

import ast
import json
import math
import operator
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

from tools.builtins.tool_def import Tool, ToolOutput

CHECK_TIMEOUT = 10
_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod}
_FUNCTIONS = {"round": round, "abs": abs, "min": min, "max": max}


def _calculate_number(expression: str):
    """Interpret a bounded numeric AST; never use eval or import user expressions."""
    if not isinstance(expression, str) or not expression or len(expression) > 1024:
        raise ValueError("expression must contain 1..1024 characters")
    tree = ast.parse(expression, mode="eval")
    if sum(1 for _ in ast.walk(tree)) > 64:
        raise ValueError("expression is too complex")

    def number(value):
        if type(value) not in (int, float) or (isinstance(value, int) and value.bit_length() > 256):
            raise ValueError("only bounded real numbers are allowed")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("result must be finite")
        return value

    def visit(node):
        if isinstance(node, ast.Constant):
            return number(node.value)
        if isinstance(node, ast.UnaryOp) and type(node.op) in (ast.UAdd, ast.USub):
            return number(visit(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1))
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
            return number(_BINARY[type(node.op)](visit(node.left), visit(node.right)))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _FUNCTIONS and not node.keywords and 1 <= len(node.args) <= 8):
            return number(_FUNCTIONS[node.func.id](*(visit(arg) for arg in node.args)))
        raise ValueError("use numeric literals, + - * / // %, and round/abs/min/max only")

    return visit(tree.body)


def calculate(expression: str | None = None, expressions: list[str] | None = None) -> ToolOutput:
    """Single-value compatibility plus a bounded, ordered batch of independent expressions."""
    if (expression is None) == (expressions is None):
        raise ValueError("provide exactly one of expression or expressions")
    if expressions is None:
        result = _calculate_number(expression)
        return ToolOutput(repr(result), {"expression": expression, "result": result, "acceptance_evidence": False})
    if not isinstance(expressions, list) or not 1 <= len(expressions) <= 16:
        raise ValueError("expressions must be a list containing 1..16 numeric expressions")
    results = []
    for index, item in enumerate(expressions):
        try:
            results.append(_calculate_number(item))
        except (ValueError, SyntaxError, TypeError, ArithmeticError) as exc:
            raise ValueError(f"expressions[{index}]: {exc}") from exc
    return ToolOutput(json.dumps(results), {"expressions": expressions, "results": results, "acceptance_evidence": False})


def make_calculate_tool():
    return Tool("calculate", "Calculate expected values from specification literals using Python float/round semantics. Supply expression for one number, or expressions for an ordered batch (1..16 strings) to avoid repeated calls. Supports + - * / // %, round/abs/min/max. No project code is executed.",
                {"type": "object", "properties": {"expression": {"type": "string"},
                 "expressions": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 16}},
                 "oneOf": [{"required": ["expression"]}, {"required": ["expressions"]}],
                 "additionalProperties": False}, calculate)


def _run_check(root: Path, temporary: Path, timeout: float) -> tuple[int, str]:
    # Ignore parent pytest configs/plugins and expose only this workspace to imports.
    bootstrap = ("import sys,pytest;sys.path.insert(0,sys.argv[1]);"
                 "raise SystemExit(pytest.main(['-q','-s','-p','no:cacheprovider',"
                 "'--confcutdir',sys.argv[2],'--basetemp',sys.argv[2]+'/pytest-temp',"
                 "'-c',sys.argv[2]+'/pytest.ini',sys.argv[2]+'/test_check.py']))")
    allowed_env = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "LANG", "LC_ALL"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed_env}
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    env.update(TEMP=str(temporary), TMP=str(temporary), TMPDIR=str(temporary))
    options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
               else {"start_new_session": True})
    # Redirect output to a disposable file, avoiding unbounded parent RAM usage.
    with (temporary / "output.log").open("w+b") as output:
        process = subprocess.Popen([sys.executable, "-I", "-B", "-X", "utf8", "-c", bootstrap,
                                    str(root), str(temporary)], cwd=root, env=env,
                                   stdout=output, stderr=subprocess.STDOUT, **options)
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                try:
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                   capture_output=True, timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            code = -1
        output.seek(0, os.SEEK_END)
        output.seek(max(0, output.tell() - 6000))
        tail = output.read().decode("utf-8", errors="replace")
    return code, ("Temporary check timed out.\n" if code == -1 else "") + tail


def make_scratch_check_tool(goal, ledger):
    def scratch_check(code: str):
        spec = goal.spec
        if not goal.active or spec is None or spec.plan is None:
            raise ValueError("temporary checks require an active task contract")
        if spec.acceptance == "none":
            raise ValueError("checks were disabled for this goal")
        if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > 8192:
            raise ValueError("provide 1..8192 bytes of pytest code")
        root = Path(spec.workspace_root).resolve(strict=True)
        scratch = root / "_scratch"
        # Validate the actual absolute target before creation and recursive cleanup.
        # Do not follow a pre-existing scratch symlink/junction, even inside root.
        if scratch.is_symlink() or (scratch.exists() and scratch.resolve() != scratch):
            raise ValueError("scratch directory must not be a link or junction")
        scratch.resolve().relative_to(root)
        scratch.mkdir(exist_ok=True)
        ledger.note_verification(False)  # Executed Python may change files; invalidate old evidence.
        with tempfile.TemporaryDirectory(prefix="check_", dir=scratch) as raw:
            temporary = Path(raw).resolve(strict=True)
            temporary.relative_to(scratch.resolve(strict=True))
            (temporary / "pytest.ini").write_bytes(b"[pytest]\n")
            (temporary / "test_check.py").write_text(code, encoding="utf-8")
            exit_code, output = _run_check(root, temporary, CHECK_TIMEOUT)
        return ToolOutput(f"Temporary check exit_code={exit_code}; files cleaned. This is not project acceptance evidence.\n{output}",
                          {"scratch_check": {"exit_code": exit_code, "cleaned": True}, "acceptance_evidence": False})

    return Tool("scratch_check", "Run a short disposable pytest check (10s), with print output and automatic cleanup."
                " Derive assertions from the specification; never sample the implementation to invent expected values. "
                "Provide def test_* functions. Trusted Python execution, same trust as project tests. "
                "Does not replace run_tests or satisfy completion.",
                {"type": "object", "properties": {"code": {"type": "string"}},
                 "required": ["code"], "additionalProperties": False}, scratch_check,
                parallelism="exclusive", timeout=20)
