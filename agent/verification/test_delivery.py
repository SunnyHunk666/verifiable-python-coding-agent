"""Execution evidence for structured test-generation steps (not a semantic grader)."""
import ast
import hashlib
import operator
from dataclasses import dataclass
from pathlib import Path

from agent.verification.requirement_evidence import current_pytest_observations


def _inventory_nodes(path):
    if not path.exists():
        return {}, None
    try:
        tree = ast.parse(path.read_bytes())
    except (OSError, SyntaxError, ValueError, RecursionError):
        return None
    result = {}

    def visit(body, prefix=""):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                result[prefix + node.name] = node
            elif isinstance(node, ast.ClassDef):
                visit(node.body, prefix + node.name + "::")
    visit(tree.body)
    return result, tree


def _hash_nodes(nodes):
    return {name: hashlib.sha256(ast.dump(node).encode()).hexdigest() for name, node in nodes.items()}


def inventory_test_functions(path):
    """Inventory ordinary pytest functions/methods, ignoring formatting/comments."""
    parsed = _inventory_nodes(path)
    return _hash_nodes(parsed[0]) if parsed is not None else None


_LITERAL_COMPARISONS = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
                        ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}


def _literal_truth(node):
    """Only evaluate a tiny, explicit set of constant-only expressions."""
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = _literal_truth(node.operand)
        return None if value is None else not value
    if isinstance(node, ast.BoolOp):
        values = [_literal_truth(n) for n in node.values]
        if any(v is None for v in values):
            return None
        return all(values) if isinstance(node.op, ast.And) else any(values)
    if isinstance(node, ast.Compare) and all(isinstance(n, ast.Constant) for n in (node.left, *node.comparators)):
        try:
            if all(type(op) in _LITERAL_COMPARISONS for op in node.ops):
                return all(_LITERAL_COMPARISONS[type(op)](a.value, b.value)
                           for a, b, op in zip([node.left, *node.comparators], node.comparators, node.ops))
        except (TypeError, ValueError):
            pass
    return None


def _empty_statement(stmt):
    return (isinstance(stmt, ast.Pass)
            or isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
            or isinstance(stmt, ast.Return) and (stmt.value is None or isinstance(stmt.value, ast.Constant))
            or isinstance(stmt, ast.Assert) and _literal_truth(stmt.test) is True)


def _implicit_fixture(tree):
    if tree is None:
        return False
    # Explicitly declared autouse fixtures / module fixture marks can give an
    # otherwise empty body real behavior. Do not infer that they are useless.
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and any(k.arg == "autouse" and _literal_truth(k.value) is not False for k in dec.keywords):
                    return True
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
            if any(isinstance(n, ast.Attribute) and n.attr == "usefixtures" for n in ast.walk(node.value)):
                return True
    return False


def obvious_empty_tests(path, root, *, parsed=None):
    """Reject only plain functions whose entire body is demonstrably inert.

    Fixture arguments, decorators and non-plain classes may perform behavior
    via pytest/unittest setup; leave uncertain cases to execution evidence.
    """
    parsed = parsed if parsed is not None else _inventory_nodes(path)
    if parsed is None:
        return set()
    nodes, tree = parsed
    if _implicit_fixture(tree):
        return set()
    for parent in path.parents:
        if not parent.is_relative_to(root):
            break
        conftest = parent / "conftest.py"
        if conftest.is_file():
            try:
                if not conftest.resolve().is_relative_to(root) or conftest.stat().st_size > 512 * 1024:
                    return set()
                if _implicit_fixture(ast.parse(conftest.read_bytes())):
                    return set()
            except (OSError, SyntaxError, ValueError, RecursionError):
                return set()  # Uncertain external fixture context.
    plain_classes = set()
    for cls in (tree.body if tree is not None else []):
        if not isinstance(cls, ast.ClassDef):
            continue
        # Only plain pytest classes. Inheritance, class decorators, setup
        # hooks or class-level marks may perform the actual verification.
        if (not cls.bases and not cls.keywords and not cls.decorator_list
                and all((isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"))
                        or isinstance(n, ast.Pass) or (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                                                     and isinstance(n.value.value, str)) for n in cls.body)):
            plain_classes.add(cls.name)
    rejected = set()
    for name, node in nodes.items():
        args = node.args
        positional = [*args.posonlyargs, *args.args]
        plain_method = (name.count("::") == 1 and name.partition("::")[0] in plain_classes
                        and len(positional) == 1 and positional[0].arg == "self")
        if (node.decorator_list or args.kwonlyargs or args.vararg or args.kwarg
                or (not plain_method and ("::" in name or positional))):
            continue
        if all(_empty_statement(stmt) for stmt in node.body):
            rejected.add(name)
    return rejected


def baseline_key(step, name):
    return f"{step}:{Path(name).as_posix()}"


@dataclass(frozen=True)
class SubmissionIssue:
    code: str
    message: str
    functions: tuple[str, ...] = ()


def submitted_nodes(progress, root, changed):
    """Require concrete new/changed test bodies, not merely a changed file hash."""
    # A model cannot hide a second generated artifact by omitting it from
    # complete_task's artifact argument. Compare every file touched this step.
    prefix = f"{progress.index}:"
    tracked = {}
    try:
        for key in progress.test_function_baselines:
            if not key.startswith(prefix):
                continue
            relative = Path(key[len(prefix):])
            path = root / relative
            if not path.resolve().is_relative_to(root):
                return None, SubmissionIssue("outside_workspace", "A recorded test artifact is outside the workspace.")
            if path.is_file():
                tracked[str(relative)] = hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, RuntimeError, ValueError):
        return None, SubmissionIssue("artifact_check_unavailable", "Cannot check all recorded test artifacts.")
    omitted = {Path(n).as_posix() for n in progress.changed_artifacts(tracked)} - {Path(n).as_posix() for n in changed}
    if omitted:
        return None, SubmissionIssue("omitted_artifacts", "List all changed test artifacts in this step: " + ", ".join(sorted(omitted)))
    nodes = {}
    for name in changed:
        key = baseline_key(progress.index, name)
        before = progress.test_function_baselines.get(key)
        parsed = _inventory_nodes(root / name)
        if before is None or parsed is None:
            return None, SubmissionIssue("test_ast_unavailable", f"Cannot establish new test functions for {name}; use ordinary pytest test functions.")
        after = _hash_nodes(parsed[0])
        added = sorted(n for n, digest in after.items() if before.get(n) != digest)
        if not added:
            return None, SubmissionIssue("no_changed_test_function", f"No new or changed test function in {name}. Deliver executable tests, not only file formatting.")
        empty = sorted(set(added) & obvious_empty_tests(root / name, root, parsed=parsed))
        if empty:
            return None, SubmissionIssue("empty_test_body", (f"Obvious empty test body in {Path(name).as_posix()}: {', '.join(empty)}. "
                          "A pass, literal return or constant-true assertion alone is not a test deliverable; "
                          "exercise the intended behavior (assertions are not mandatory for no-exception tests)."),
                          tuple(f"{Path(name).as_posix()}::{n}" for n in empty))
        nodes[Path(name).as_posix()] = added
    return nodes, None


def delivery_evidence(goal, ledger, *, spec=None, check_workspace=True):
    spec = spec if spec is not None else goal.spec
    progress = goal.progress
    if progress is None or not any(t.test_subjects is not None for t in progress.plan.tasks):
        return []
    root = Path(spec.workspace_root).resolve()
    current, observed = current_pytest_observations(goal, ledger, spec=spec, check_workspace=check_workspace)
    rows = []
    latest = {Path(n).as_posix(): d for receipt in progress.receipts.values()
              for n, d in receipt.get("artifacts", {}).items()}
    for step, task in enumerate(progress.plan.tasks):
        if task.test_subjects is None:
            continue
        receipt = progress.receipts.get(str(step), {})
        files = []
        for name, functions in receipt.get("test_nodes", {}).items():
            path = root / name
            try:
                unchanged = path.resolve().is_relative_to(root) and hashlib.sha256(path.read_bytes()).hexdigest() == latest.get(name)
            except (OSError, RuntimeError):
                unchanged = False
            results = []
            empty = obvious_empty_tests(path, root) if current and unchanged else set()
            for function in functions:
                prefix = name + "::" + function
                matches = {n: sorted(s) for n, s in observed.items() if n == prefix or n.startswith(prefix + "[")}
                status = ("not_verified" if not current or not unchanged else "empty_body" if function in empty
                          else "not_collected" if not matches
                          else "passed" if all(s == ["passed"] for s in matches.values()) else "not_passed")
                results.append({"function": function, "status": status, "nodes": matches})
            files.append({"file": name, "functions": results})
        status = ("not_required" if spec.acceptance == "none" else "passed" if files and
                  all(f["functions"] and all(n["status"] == "passed" for n in f["functions"]) for f in files)
                  else "unverified")
        from agent.planning.discovery_binding import effective_test_subjects
        rows.append({"step_id": step, "subjects": [s.to_dict() for s in effective_test_subjects(progress,step)],
                     "status": status, "files": files})
    return rows


def delivery_rejection(goal, ledger, *, check_workspace=True):
    if goal.spec.acceptance != "tests":
        return None
    for row in delivery_evidence(goal, ledger, check_workspace=check_workspace):
        if row["status"] != "passed":
            names = [f"{f['file']}::{n['function']} ({n['status']})" for f in row["files"]
                     for n in f["functions"] if n["status"] != "passed"]
            return row["step_id"], (f"Generated tests at step {row['step_id']} lack passing execution evidence: "
                                    + (", ".join(names) or "no submitted test functions")
                                    + ". Run the actual generated tests with pytest; fix collection, skips or failures.")
    return None
