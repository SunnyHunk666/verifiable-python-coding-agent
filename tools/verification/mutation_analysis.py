"""Small deterministic AST-guided, source-preserving Python mutation inventory.

This is a sampled quality probe, not a complete mutation engine. Each candidate
replaces one lexical token inside a selected function body in a disposable copy.
"""
import ast
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
import io
import tokenize


OPERATORS = {
    ast.Lt: ("<", "<="), ast.LtE: ("<=", "<"),
    ast.Gt: (">", ">="), ast.GtE: (">=", ">"),
    ast.Eq: ("==", "!="), ast.NotEq: ("!=", "=="),
    ast.Add: ("+", "-"), ast.Sub: ("-", "+"), ast.Mult: ("*", "+"),
    ast.And: ("and", "or"), ast.Or: ("or", "and"),
}


@dataclass(frozen=True)
class Mutation:
    symbol: str
    line: int
    column: int
    start: int
    end: int
    before: str
    after: str
    operator: str

    def describe(self):
        return {"symbol": self.symbol, "line": self.line, "column": self.column,
                "before": self.before, "after": self.after, "operator": self.operator}


class Inventory:
    def __init__(self, source: bytes, symbol: str):
        self.encoding = tokenize.detect_encoding(io.BytesIO(source).readline)[0]
        self.text = source.decode(self.encoding)
        tree = ast.parse(source)
        lines = self.text.splitlines(keepends=True)
        offsets = [0]
        for line in lines:
            offsets.append(offsets[-1] + len(line))

        def offset(position):
            row, col = position
            return offsets[row - 1] + col

        def ast_offset(node, *, end=False):
            row = node.end_lineno if end else node.lineno
            byte_col = node.end_col_offset if end else node.col_offset
            return offset((row, len(lines[row - 1].encode("utf-8")[:byte_col].decode("utf-8"))))

        tokens = [(t, offset(t.start), offset(t.end)) for t in tokenize.generate_tokens(io.StringIO(self.text).readline)
                  if t.type in (tokenize.OP, tokenize.NAME, tokenize.NUMBER)]
        starts = [a for _, a, _ in tokens]
        functions = []

        def collect(body, prefix=""):
            for node in body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    name = prefix + node.name
                    if not isinstance(node, ast.ClassDef):
                        functions.append((name, node))
                    collect(node.body, name + ".")
                else:
                    # Definitions can occur under if/try/etc.
                    for child in ast.iter_child_nodes(node):
                        if isinstance(child, ast.stmt):
                            collect([child], prefix)
        collect(tree.body)
        if symbol:
            exact = [item for item in functions if item[0] == symbol]
            matches = exact or [item for item in functions if item[0].split(".")[-1] == symbol]
            if len(matches) > 1:
                raise ValueError(f"Ambiguous implementation symbol {symbol}")
            functions = matches or [item for item in functions if item[0].startswith(symbol + ".")]
        if not functions:
            raise ValueError("No statically identifiable function bodies for the subject")
        self.symbols = tuple(name for name, _ in functions)
        self.statement_lines = set()
        candidates = {}

        def walk(node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return
            yield node
            for child in ast.iter_child_nodes(node):
                yield from walk(child)

        def add(name, lower, upper, old, new, operator):
            matches = [(t, a, b) for t, a, b in tokens[bisect_left(starts, lower):bisect_right(starts, upper)]
                       if lower <= a < b <= upper and t.string == old]
            if len(matches) != 1:
                return
            t, a, b = matches[0]
            candidates[(a, b)] = Mutation(name, t.start[0], t.start[1] + 1, a, b, old, new, operator)

        def binary(name, left, right, operator):
            if type(operator) in OPERATORS:
                old, new = OPERATORS[type(operator)]
                add(name, ast_offset(left, end=True), ast_offset(right), old, new, type(operator).__name__)

        for name, function in functions:
            for statement in function.body:
                for node in walk(statement):
                    if (isinstance(node, ast.stmt) and not isinstance(node, (ast.Global, ast.Nonlocal))
                            and not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                                     and isinstance(node.value.value, str))):
                        self.statement_lines.add(node.lineno)
                    if isinstance(node, ast.Compare):
                        for left, right, operator in zip([node.left, *node.comparators], node.comparators, node.ops):
                            binary(name, left, right, operator)
                    elif isinstance(node, ast.BinOp):
                        binary(name, node.left, node.right, node.op)
                    elif isinstance(node, ast.BoolOp):
                        for left, right in zip(node.values, node.values[1:]):
                            binary(name, left, right, node.op)
                    elif isinstance(node, ast.Constant) and type(node.value) is bool:
                        add(name, ast_offset(node), ast_offset(node, end=True), str(node.value), str(not node.value), "BoolConstant")
                    elif isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) and type(node.value.value) is int:
                        value = node.value
                        add(name, ast_offset(value), ast_offset(value, end=True), str(value.value),
                            "1" if value.value == 0 else "0", "ReturnConstant")
        self.candidates = tuple(sorted(candidates.values(), key=lambda c: (c.line, c.column, c.operator)))

    def variant(self, candidate):
        if candidate not in self.candidates or self.text[candidate.start:candidate.end] != candidate.before:
            raise ValueError("Mutation no longer matches its source token")
        text = self.text[:candidate.start] + candidate.after + self.text[candidate.end:]
        data = text.encode(self.encoding)
        compile(data, "<mutation>", "exec")  # Syntax/compile validity only, no execution.
        return data
