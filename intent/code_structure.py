"""Conservative structural evidence for unmarked code in a prose message.

Explicit fenced/quoted/inline spans remain the responsibility of spans.py.
Whole-line classification requires syntax evidence, not one operator anywhere
in the line. Mixed lines remain verbatim for grounding; balanced local code
expressions are masked only in the action-word projection.
"""
from __future__ import annotations

import ast
import re
from functools import lru_cache

_MAX_LINE = 4096
_MAX_EXPRESSION = 1024
_MAX_DEPTH = 32
_PY_KEYWORD = re.compile(r'^\s*(?:def|class|import|from|return|raise|assert|del|pass|break|continue|if|elif|else|for|while|try|except|finally|with|async)\b')
_PY_HEADER = re.compile(r'^(?:async\s+)?(?:def\s+[^\W\d]\w*\s*\([^\n]*\)\s*(?:->\s*[^:\n]+)?|class\s+[^\W\d]\w*(?:\([^\n]*\))?)\s*:\s*(?:#.*)?$|^(?:async\s+)?(?:if|elif|for|while|with)\b.+:\s*(?:#.*)?$|^(?:else|try|finally|except(?:\s+[^:]+)?):\s*(?:#.*)?$')
_PY_INCOMPLETE_HEADER = re.compile(r'^(?:async\s+)?def\s+[A-Za-z_]\w*\s*\([A-Za-z0-9_,\s:=*]*$')
_DECORATOR = re.compile(r'^@[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?:\([^\n]*\))?\s*$')
_CPP_DIRECTIVE = re.compile(r'^#\s*(?:include|define)\b')
_JS_HEADER = re.compile(r'^(?:async\s+)?function\s+[A-Za-z_$][\w$]*\s*\([^\n]*\)\s*\{?\s*$|^(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*=\s*.+$|^(?:if|for|while|switch|catch)\s*\(.+\)\s*\{?\s*$')
_C_HEADER = re.compile(r'^(?:(?:public|private|protected|static|const|virtual|inline)\s+)*(?:void|int|float|double|bool|char|long|short|auto|unsigned|string|[A-Za-z_]\w*::[A-Za-z_]\w*)\s+[*&\s]*[A-Za-z_]\w*\s*(?:\([^\n]*\)\s*\{?\s*;?|=.+;|;)\s*$|^(?:struct|enum|class)\s+[A-Za-z_]\w*\s*\{\s*$')
_ARROW_EXPR = re.compile(r'^(?:[A-Za-z_]\w*|\([^()]*\))\s*=>\s*[^\n]+$|^[A-Za-z_]\w*(?:(?:::|->)[A-Za-z_]\w*)+(?:\([^\n]*\))?\s*;?\s*$')
_QUOTED = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
_PROSE_PUNCT = re.compile(r'[\u3400-\u9fff，。！？；：、“”‘’]')
_ATOM = re.compile(r'(?<![A-Za-z0-9_./\\-])[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*[ \t]*(?=[(\[])',re.ASCII)
_QUALIFIED_LINK = re.compile(r'(?<![A-Za-z0-9_./\\-])[A-Za-z_][A-Za-z0-9_]*(?:(?:::|->)[A-Za-z_][A-Za-z0-9_]*)+(?![A-Za-z0-9_./\\-])',re.ASCII)
_MEMBER = re.compile(r'\.[A-Za-z_][A-Za-z0-9_]*',re.ASCII)
_OPEN = {'(':')','[':']','{':'}'}


def _python_statement(body):
    try:
        statements = ast.parse(body).body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    if not statements:return False
    def code(stmt):
        if isinstance(stmt, ast.Expr):
            return isinstance(stmt.value, (ast.Call,ast.Subscript,ast.Lambda,ast.List,ast.Dict,ast.Set,ast.Tuple))
        return isinstance(stmt,ast.stmt)
    return all(code(stmt) for stmt in statements)


@lru_cache(maxsize=1024)
def is_bare_code_line(line: str) -> bool:
    """Recognize complete code or a recognizable standalone syntax fragment.

    Python syntax is tested before prose heuristics, so a real statement with
    Chinese strings or comments stays code. A slice/operator in an otherwise
    natural-language line is not sufficient evidence to blank that line.
    """
    body=line.strip()
    if not body:return False
    if len(body)<=_MAX_LINE and (_PY_KEYWORD.match(body) or re.search(r'[=()\[\]{}:;]',body)) and _python_statement(body):
        return True
    if _PY_HEADER.fullmatch(body) or _PY_INCOMPLETE_HEADER.fullmatch(body) or _DECORATOR.fullmatch(body) or _CPP_DIRECTIVE.match(body):
        # Incomplete headers and preprocessor statements require their own
        # recognizable prefix, not merely an incidental operator.
        return True
    if body in ('{','}','};'):return True
    # Non-Python syntax is intentionally narrow. Ignore string literals when
    # distinguishing prose from syntax (e.g. JS const with a Chinese string).
    syntax=_QUOTED.sub('""',body)
    if _PROSE_PUNCT.search(syntax):return False
    return bool(_JS_HEADER.fullmatch(body) or _C_HEADER.fullmatch(body) or _ARROW_EXPR.fullmatch(body))


def code_line_flags(lines):
    """Share classification between masking and code detection.

    Indentation alone is not code. An indented continuation (including a
    comment/docstring or incomplete statement) next to a recognized bare code
    line belongs to that code block. Unindented comments adjacent to actual
    code are data as well. No natural-language paragraph is masked just for
    containing ::, ->, =>, braces or an indented bullet.
    """
    flags=[is_bare_code_line(line.rstrip('\r\n')) for line in lines]
    active=False
    for i,line in enumerate(lines):
        if flags[i]:active=True;continue
        if not line.strip():continue
        # A dedented ordinary prose line ends a bare block. Indented lines
        # following real code are treated as code continuation, as before.
        if active and (line.startswith(('    ','\t')) or line.lstrip().startswith('#')):
            flags[i]=True
        else:active=False
    # Leading comments before immediately following code also belong to it.
    active=False
    for i in range(len(lines)-1,-1,-1):
        if flags[i]:active=True;continue
        if not lines[i].strip():continue
        if active and lines[i].lstrip().startswith('#'):
            flags[i]=True
        else:active=False
    return flags


def mask_bare_code_lines(text: str) -> str:
    lines=text.splitlines(keepends=True);flags=code_line_flags(lines)
    result=[]
    for line,flag in zip(lines,flags):
        body=line.rstrip('\r\n')
        result.append(' '*len(body)+line[len(body):] if flag else line)
    return ''.join(result)


def _balanced_end(text,start,limit):
    stack=[];quote='';escaped=False
    for i in range(start,limit):
        char=text[i]
        if char in '\r\n':return None
        if quote:
            if escaped:escaped=False
            elif char=='\\':escaped=True
            elif char==quote:quote=''
            continue
        if char in ('"',"'"):
            quote=char;continue
        if char in _OPEN:
            stack.append(_OPEN[char])
            if len(stack)>_MAX_DEPTH:return None
        elif char in ')]}':
            if not stack or stack.pop()!=char:return None
            if not stack:return i+1
    return None


def _expression_end(text,match):
    start=match.start();cursor=match.end();limit=min(len(text),start+_MAX_EXPRESSION)
    while cursor<limit and text[cursor] in '([':
        end=_balanced_end(text,cursor,limit)
        if end is None:return None
        cursor=end
        # A call/subscript may be followed by a qualified member or another
        # call/subscript (Clock().parse(text), data[0][1]).
        while member:=_MEMBER.match(text,cursor,limit):cursor=member.end()
    candidate=text[start:cursor]
    try:
        node=ast.parse(candidate,mode='eval').body
    except (SyntaxError,ValueError,RecursionError,MemoryError):return None
    return cursor if isinstance(node,(ast.Call,ast.Subscript,ast.Attribute)) else None


def is_inline_expression(text: str) -> bool:
    """A complete recognized expression can be requirement data, not a command."""
    text = text.strip()
    match = _ATOM.match(text)
    return bool(match and _expression_end(text, match) == len(text))


def mask_inferred_inline(text: str) -> str:
    """Blank bounded local code expressions, retaining all source offsets.

    Applied only to the action projection. Raw mixed text stays available for
    quotes, paths, symbols and requirements. This is not a general lexer;
    expressions without recognizable boundaries are left to the semantic layer.
    """
    chars=list(text);end_of_last=0
    for match in _ATOM.finditer(text):
        if match.start()<end_of_last:continue
        end=_expression_end(text,match)
        if end is None:continue
        end_of_last=end
        for i in range(match.start(),end):
            if chars[i] not in '\r\n':chars[i]=' '
    # C++ qualified expressions are not Python ASTs. Mask only the exact
    # linked identifier span, not a prose arrow or the entire sentence.
    for match in _QUALIFIED_LINK.finditer(''.join(chars)):
        for i in range(*match.span()):chars[i]=' '
    return ''.join(chars)
