"""从 SWE-bench Verified 提炼的轻量任务集。

这些任务来自真实 GitHub issue，但把核心 bug 降维成自包含的 Python 文件，
让 agent 能在本地沙盒里修，判分确定性（不 clone 仓库、不跑真实测试）。

来源标注在 Task.source = "swe-bench"，原始实例 id 见每个任务的注释。

提炼方法（可复用，加新任务照做）：
  1. 用 swebench_loader.load_swebench() 读实例，看 problem_statement + patch
  2. 把 bug 复现成一个自包含 .py 文件（setup 写入「bug 态」代码）
  3. 写 grade：验证「修复态行为」+「回归保护」（原校验没被破坏）

本文件与 tasks.py 的区别：tasks.py 是手写示例，这里是真实 bug 降维。
"""

from __future__ import annotations

from pathlib import Path

from tasks import Task


# ---------------------------------------------------------------------------
# 任务 1：pallets__flask-5014 — Blueprint 不允许空 name
# ---------------------------------------------------------------------------

BLUEPRINTS_BUGGY = '''\
class Blueprint:
    """Flask Blueprint 的简化实现。"""

    def __init__(self, name, import_name, url_prefix=None):
        self.name = name
        self.import_name = import_name
        self.url_prefix = url_prefix
        if "." in name:
            raise ValueError("'name' may not contain a dot '.' character.")
'''


def _setup_blueprint(d: Path) -> None:
    (d / "blueprints.py").write_text(BLUEPRINTS_BUGGY, encoding="utf-8")


def _grade_blueprint_empty_name(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "blueprints.py"
    if not f.exists():
        return False, "blueprints.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"blueprints.py 无法执行: {e}"
    Blueprint = ns.get("Blueprint")
    if not callable(Blueprint):
        return False, "未定义 Blueprint 类"

    # 空 name（"" 和 None）应抛 ValueError
    for empty in ("", None):
        try:
            Blueprint(empty, "app")
            return False, f"空 name {empty!r} 未抛异常"
        except ValueError:
            pass
        except Exception as e:
            return False, f"空 name {empty!r} 抛了 {type(e).__name__}，应抛 ValueError"

    # 正常 name 应成功
    try:
        Blueprint("mybp", "app")
    except Exception as e:
        return False, f"正常 name 不应抛异常: {e}"

    # 含点的 name 仍应抛 ValueError（回归保护：原有校验没被破坏）
    try:
        Blueprint("a.b", "app")
        return False, "含点的 name 未抛异常（原有校验被破坏）"
    except ValueError:
        pass

    return True, "空 name 抛 ValueError，正常/含点 name 行为正确"


# ---------------------------------------------------------------------------
# 任务 2：psf__requests-5414 — host 以 '.' 开头应抛 InvalidURL
# ---------------------------------------------------------------------------

URLCHECK_BUGGY = '''\
class InvalidURL(ValueError):
    """URL 不合法。"""


def prepare_url_host(host):
    """校验 URL host。"""
    if host.startswith('*'):
        raise InvalidURL('URL has an invalid label.')

    labels = host.split('.')
    if any(not lbl for lbl in labels):
        raise UnicodeError("label empty or too long")
    return host
'''


def _setup_urlcheck(d: Path) -> None:
    (d / "urlcheck.py").write_text(URLCHECK_BUGGY, encoding="utf-8")


def _grade_url_host_label(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "urlcheck.py"
    if not f.exists():
        return False, "urlcheck.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"urlcheck.py 无法执行: {e}"
    InvalidURL = ns.get("InvalidURL")
    fn = ns.get("prepare_url_host")
    if not callable(fn):
        return False, "未定义 prepare_url_host 函数"

    # '.' 开头应抛 InvalidURL（而不是 UnicodeError）
    try:
        fn(".example.com")
        return False, "'.example.com' 未抛异常"
    except InvalidURL:
        pass
    except Exception as e:
        return False, f"'.example.com' 抛了 {type(e).__name__}，应抛 InvalidURL"

    # '*' 开头应抛 InvalidURL（回归保护）
    try:
        fn("*.example.com")
        return False, "'*.example.com' 未抛异常"
    except InvalidURL:
        pass

    # 正常 host 应通过
    try:
        fn("example.com")
    except Exception as e:
        return False, f"正常 host 不应抛异常: {e}"

    return True, "'.'/'*' 开头抛 InvalidURL，正常 host 通过"


# ---------------------------------------------------------------------------
# 任务 3：psf__requests-1142 — GET/HEAD 无 body 不应加 Content-Length
# ---------------------------------------------------------------------------

HEADERS_BUGGY = '''\
def prepare_content_length(method, body):
    """计算 Content-Length 头。"""
    headers = {}
    if hasattr(body, 'seek') and hasattr(body, 'tell'):
        body.seek(0, 2)
        headers['Content-Length'] = str(body.tell())
        body.seek(0, 0)
    elif body is not None:
        headers['Content-Length'] = str(len(body))
    else:
        headers['Content-Length'] = '0'
    return headers
'''


def _setup_headers(d: Path) -> None:
    (d / "headers.py").write_text(HEADERS_BUGGY, encoding="utf-8")


def _grade_content_length(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "headers.py"
    if not f.exists():
        return False, "headers.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"headers.py 无法执行: {e}"
    fn = ns.get("prepare_content_length")
    if not callable(fn):
        return False, "未定义 prepare_content_length 函数"

    # GET/HEAD 无 body → 不应有 Content-Length
    for m in ("GET", "HEAD"):
        h = fn(m, None)
        if "Content-Length" in h:
            return False, f"{m} 无 body 不应有 Content-Length 头"

    # POST 无 body → 应有 Content-Length: 0
    h = fn("POST", None)
    if h.get("Content-Length") != "0":
        return False, "POST 无 body 应有 Content-Length: 0"

    # 有 body → 应有正确长度
    h = fn("POST", b"hello")
    if h.get("Content-Length") != "5":
        return False, "POST body=b'hello' 应有 Content-Length: 5"

    return True, "GET/HEAD 无 body 不加 Content-Length，其余正确"


# ---------------------------------------------------------------------------
# 任务 4：psf__requests-1766 — Digest Auth 的 qop 指令应按 RFC2617 加引号
# ---------------------------------------------------------------------------

QOP_BUGGY = '''\
def build_digest_header(entdig, qop, ncvalue, cnonce):
    """拼装 Digest 认证头。"""
    base = "Digest "
    if entdig:
        base += ', digest="%s"' % entdig
    if qop:
        base += ', qop=auth, nc=%s, cnonce="%s"' % (ncvalue, cnonce)
    return base
'''


def _setup_qop(d: Path) -> None:
    (d / "digest.py").write_text(QOP_BUGGY, encoding="utf-8")


def _grade_qop(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "digest.py"
    if not f.exists():
        return False, "digest.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"digest.py 无法执行: {e}"
    fn = ns.get("build_digest_header")
    if not callable(fn):
        return False, "未定义 build_digest_header 函数"

    # 有 qop → 必须输出 qop="auth"（带引号），不能是裸 qop=auth
    out = fn("abc123", True, "00000001", "xyz")
    if ', qop="auth"' not in out:
        return False, f"qop 值未加引号: {out!r}"
    if ", qop=auth," in out:
        return False, f"qop 仍是裸值未加引号: {out!r}"

    # 无 qop → 不应出现 qop 字段（回归保护）
    out2 = fn("abc123", False, "00000001", "xyz")
    if "qop" in out2:
        return False, "qop 为 False 时不应输出 qop 字段"

    # 无 digest（entdig 为空）→ 不应出现 digest= 部分（回归保护）
    out3 = fn("", True, "00000001", "xyz")
    if "digest=" in out3:
        return False, "entdig 为空时不应输出 digest= 部分"

    return True, 'qop 加了引号 "auth"，其余分支行为正确'


# ---------------------------------------------------------------------------
# 任务 5：psf__requests-1921 — 值为 None 的会话级默认头应被移除
# ---------------------------------------------------------------------------

MERGE_BUGGY = '''\
def merge_setting(request_setting, session_setting):
    """合并请求级与会话级设置。"""
    merged = dict(session_setting)
    for k, v in request_setting.items():
        if v is None:
            del merged[k]
        else:
            merged[k] = v
    return merged
'''


def _setup_merge(d: Path) -> None:
    (d / "merge.py").write_text(MERGE_BUGGY, encoding="utf-8")


def _grade_merge(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "merge.py"
    if not f.exists():
        return False, "merge.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"merge.py 无法执行: {e}"
    fn = ns.get("merge_setting")
    if not callable(fn):
        return False, "未定义 merge_setting 函数"

    # 会话级 None 值应被移除（核心 bug）
    r = fn({}, {"Accept-Encoding": None, "Accept": "*/*"})
    if "Accept-Encoding" in r:
        return False, f"会话级 None 值未被移除: {r!r}"

    # 请求级 None 值应被移除（已有逻辑，回归保护）
    r2 = fn({"X-Token": None}, {"X-Token": "abc"})
    if "X-Token" in r2:
        return False, f"请求级 None 值应被删除: {r2!r}"

    # 正常值应保留且请求级覆盖会话级（回归保护）
    r3 = fn({"Accept": "app/json"}, {"Accept": "*/*", "Keep": "1"})
    if r3.get("Accept") != "app/json" or r3.get("Keep") != "1":
        return False, f"正常合并行为被破坏: {r3!r}"

    return True, "None 值（会话级/请求级）都被移除，正常值正确合并"


# ---------------------------------------------------------------------------
# 任务 6：psf__requests-2317 — bytes 方法名应解码而非 repr
# ---------------------------------------------------------------------------

METHOD_BUGGY = '''\
def normalize_method(method):
    """把 HTTP 方法名规范化为字符串。"""
    if isinstance(method, bytes):
        return str(method)
    return method
'''


def _setup_method(d: Path) -> None:
    (d / "method.py").write_text(METHOD_BUGGY, encoding="utf-8")


def _grade_method(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "method.py"
    if not f.exists():
        return False, "method.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"method.py 无法执行: {e}"
    fn = ns.get("normalize_method")
    if not callable(fn):
        return False, "未定义 normalize_method 函数"

    # bytes 方法名应解码为 'GET'，而不是 "b'GET'"
    out = fn(b"GET")
    if out == "b'GET'":
        return False, "bytes 方法名被 repr 成了字面量 \"b'GET'\""
    if out != "GET":
        return False, f"bytes 方法名应解码为 'GET'，实际 {out!r}"

    # str 输入应原样返回，且可 .upper()（回归保护）
    if fn("post") != "post":
        return False, "str 方法名不应被改动"
    if fn("post").upper() != "POST":
        return False, "str 方法名应仍可调用 .upper()"

    return True, "bytes 方法名被正确解码为 'GET'，str 输入原样返回"


# ---------------------------------------------------------------------------
# 任务 7：psf__requests-2931 — 二进制 body 不应被强制解码
# ---------------------------------------------------------------------------

PARAMS_BUGGY = '''\
def to_native_string(s):
    if isinstance(s, bytes):
        return s.decode("utf-8")
    return s


def _encode_params(data):
    """编码请求参数。"""
    if isinstance(data, (str, bytes)):
        return to_native_string(data)
    if hasattr(data, "read"):
        return data
    return data
'''


def _setup_params(d: Path) -> None:
    (d / "params.py").write_text(PARAMS_BUGGY, encoding="utf-8")


def _grade_params(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "params.py"
    if not f.exists():
        return False, "params.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"params.py 无法执行: {e}"
    fn = ns.get("_encode_params")
    if not callable(fn):
        return False, "未定义 _encode_params 函数"

    # bytes 应原样返回（相等 + 类型保持 bytes）
    binary = b"\\x00\\xff\\xfe"
    out = fn(binary)
    if not isinstance(out, bytes):
        return False, f"bytes body 被解码成了 str: {out!r}"
    if out != binary:
        return False, f"bytes body 内容被破坏: {out!r}"

    # str 应原样返回（回归保护）
    if fn("hello") != "hello":
        return False, "str 参数不应被改动"

    # 有 read 方法的对象应原样返回（回归保护）
    class Reader:
        def read(self):
            return b"x"
    reader = Reader()
    if fn(reader) is not reader:
        return False, "带 read 的对象应原样返回"

    return True, "bytes body 原样返回，str/文件对象行为不变"


# ---------------------------------------------------------------------------
# 任务 8：pytest-dev__pytest-5262 — EncodedFile.mode 不应含 'b'
# ---------------------------------------------------------------------------

MODE_BUGGY = '''\
class EncodedFile:
    """把底层字节流包装成文本流的最小封装。"""

    def __init__(self, buffer):
        self.buffer = buffer

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "buffer"), name)
'''


def _setup_mode(d: Path) -> None:
    (d / "encoded_file.py").write_text(MODE_BUGGY, encoding="utf-8")


def _grade_mode(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "encoded_file.py"
    if not f.exists():
        return False, "encoded_file.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"encoded_file.py 无法执行: {e}"
    EncodedFile = ns.get("EncodedFile")
    if not callable(EncodedFile):
        return False, "未定义 EncodedFile 类"

    class Buffer:
        mode = "wb+"

    ef = EncodedFile(Buffer())
    if ef.mode == "wb+":
        return False, "mode 透传了底层带 'b' 的值，应去掉 'b'"
    if ef.mode != "w+":
        return False, f"mode 应把 'b' 去掉后返回 'w+'，实际 {ef.mode!r}"

    # 其它属性仍应透传（回归保护）
    class Buffer2:
        mode = "wb+"
        closed = True
    ef2 = EncodedFile(Buffer2())
    if ef2.closed is not True:
        return False, "透传其它属性（closed）行为被破坏"

    return True, "mode 去掉 'b'，其它属性仍正常透传"


# ---------------------------------------------------------------------------
# 任务 9：pytest-dev__pytest-6202 — 不应把节点 ID 里的 '.[' 替换成 '['
# ---------------------------------------------------------------------------

MODPATH_BUGGY = '''\
def format_modpath(parts):
    """把路径分段拼成模块路径字符串。"""
    s = ".".join(parts)
    return s.replace(".[", "[")
'''


def _setup_modpath(d: Path) -> None:
    (d / "modpath.py").write_text(MODPATH_BUGGY, encoding="utf-8")


def _grade_modpath(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "modpath.py"
    if not f.exists():
        return False, "modpath.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"modpath.py 无法执行: {e}"
    fn = ns.get("format_modpath")
    if not callable(fn):
        return False, "未定义 format_modpath 函数"

    # 含 ".[" 的合法内容不应被改动
    out = fn(["a", ".[b]"])
    if out != "a..[b]":
        return False, f"'.[' 被错误替换掉了: {out!r}，应保持 'a..[b]'"

    # 普通路径应正常拼接（回归保护）
    if fn(["pkg", "mod"]) != "pkg.mod":
        return False, "普通路径拼接行为被破坏"

    return True, "'.[' 不再被误替换，普通路径正常拼接"


# ---------------------------------------------------------------------------
# 任务 10：pytest-dev__pytest-7521 — capfd 读取不应把 \\r 翻译成 \\n
# ---------------------------------------------------------------------------

NEWLINE_BUGGY = '''\
import io


def make_reader(raw_buffer):
    """从二进制缓冲构建文本读取器。"""
    return io.TextIOWrapper(
        raw_buffer,
        encoding="utf-8",
        errors="replace",
        write_through=True,
    )
'''


def _setup_newline(d: Path) -> None:
    (d / "capture.py").write_text(NEWLINE_BUGGY, encoding="utf-8")


def _grade_newline(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "capture.py"
    if not f.exists():
        return False, "capture.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"capture.py 无法执行: {e}"
    import io
    make_reader = ns.get("make_reader")
    if not callable(make_reader):
        return False, "未定义 make_reader 函数"

    # \\r 应被原样保留（bug 态会被翻译成 \\n）
    buf = io.BytesIO(b"a\rb\nc")
    reader = make_reader(buf)
    out = reader.read()
    if "\r" not in out:
        return False, f"CR 换行符被翻译成了 LF: {out!r}"
    if out != "a\rb\nc":
        return False, f"输出内容不符: {out!r}，期望 'a\\\\rb\\\\nc'"

    return True, "CR 换行符原样保留，没有被翻译成 LF"


# ---------------------------------------------------------------------------
# 任务 11：pytest-dev__pytest-5809 — pastebin lexer 应为 'text'
# ---------------------------------------------------------------------------

PASTEBIN_BUGGY = '''\
import sys


def build_paste_params(contents):
    """构造提交给 bpaste.net 的参数。"""
    return {
        "code": contents,
        "lexer": "python3" if sys.version_info[0] >= 3 else "python",
        "expiry": "1week",
    }
'''


def _setup_pastebin(d: Path) -> None:
    (d / "pastebin.py").write_text(PASTEBIN_BUGGY, encoding="utf-8")


def _grade_pastebin(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "pastebin.py"
    if not f.exists():
        return False, "pastebin.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"pastebin.py 无法执行: {e}"
    fn = ns.get("build_paste_params")
    if not callable(fn):
        return False, "未定义 build_paste_params 函数"

    params = fn("print('hi')")
    if params.get("lexer") != "text":
        return False, f"lexer 应为 'text'，实际 {params.get('lexer')!r}"
    if params.get("code") != "print('hi')":
        return False, "code 字段内容不符"
    if params.get("expiry") != "1week":
        return False, "expiry 字段内容不符（回归保护）"

    return True, "lexer 改为 'text'，其余字段不变"


# ---------------------------------------------------------------------------
# 任务 12：pytest-dev__pytest-5631 — mock patch 判 sentinel 应用 is 而非 in
# ---------------------------------------------------------------------------

MOCK_BUGGY = '''\
class Patching:
    """一次 patch 的信息：attribute_name 为空表示 patch 的是返回值本身。"""

    def __init__(self, attribute_name, new):
        self.attribute_name = attribute_name
        self.new = new


def num_mock_patch_args(patchings, default_sentinel):
    """统计「patch 返回默认值」的 patch 数。"""
    return len(
        [p for p in patchings if not p.attribute_name and p.new in (default_sentinel,)]
    )
'''


def _setup_mock(d: Path) -> None:
    (d / "compat.py").write_text(MOCK_BUGGY, encoding="utf-8")


def _grade_mock(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "compat.py"
    if not f.exists():
        return False, "compat.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"compat.py 无法执行: {e}"
    Patching = ns.get("Patching")
    fn = ns.get("num_mock_patch_args")
    if not callable(Patching) or not callable(fn):
        return False, "未定义 Patching / num_mock_patch_args"

    sentinel = object()

    # ndarray 风格的 new：== 比较会抛 ValueError
    class ArrayLike:
        def __eq__(self, other):
            raise ValueError("truth value ambiguous")
        def __iter__(self):
            raise ValueError

    arr = ArrayLike()
    try:
        count = fn([Patching("", arr)], sentinel)
    except ValueError:
        return False, "数组风格 new 触发 ValueError（哨兵判断用了 == 比较）"
    except Exception:
        return False, "数组风格 new 触发异常（哨兵判断应改用 is 身份比较）"
    if count != 0:
        return False, f"数组风格 new 应安全地计数 0，实际 {count}"

    # 正常 sentinel 匹配（回归保护）
    c2 = fn([Patching("", sentinel)], sentinel)
    if c2 != 1:
        return False, f"new 是 sentinel 应计 1，实际 {c2}"

    # attribute_name 非空不参与计数（回归保护）
    c3 = fn([Patching("x", sentinel)], sentinel)
    if c3 != 0:
        return False, f"attribute_name 非空不应计数，实际 {c3}"

    return True, "数组风格 new 不抛错，sentinel 用身份比较正确计数"


# ---------------------------------------------------------------------------
# 任务 13：pytest-dev__pytest-7324 — True/False/None 作标识符需加前缀
# ---------------------------------------------------------------------------

EXPR_BUGGY = '''\
def to_py_name(ident):
    """把 matcher 标识符转成 Python AST 名。"""
    return ident


def matcher_key(key):
    """从 Python 名还原 matcher 标识符。"""
    return key
'''


def _setup_expr(d: Path) -> None:
    (d / "expression.py").write_text(EXPR_BUGGY, encoding="utf-8")


def _grade_expr(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "expression.py"
    if not f.exists():
        return False, "expression.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"expression.py 无法执行: {e}"
    to_py = ns.get("to_py_name")
    mk = ns.get("matcher_key")
    if not callable(to_py) or not callable(mk):
        return False, "未定义 to_py_name / matcher_key"

    # 关键字类标识符必须加前缀绕开（核心 bug）
    for kw in ("True", "False", "None"):
        py = to_py(kw)
        if py == kw:
            return False, f"标识符 {kw!r} 未加前缀，仍是 Python 关键字"
        if mk(py) != kw:
            return False, f"前缀还原失败：matcher_key({py!r}) != {kw!r}"

    # 普通标识符应 round-trip（回归保护）
    if mk(to_py("normal_ident")) != "normal_ident":
        return False, "普通标识符 round-trip 被破坏"

    return True, "关键字标识符加了前缀且可正确还原，普通标识符 round-trip 正常"


# ---------------------------------------------------------------------------
# 任务 14：pytest-dev__pytest-10051 — caplog.clear 应原地清空 records
# ---------------------------------------------------------------------------

CAPLOG_BUGGY = '''\
class LogCaptureHandler:
    """捕获日志记录的处理器。"""

    def __init__(self):
        self.records = []

    def reset(self):
        self.records = []

    def clear(self):
        self.reset()
'''


def _setup_caplog(d: Path) -> None:
    (d / "logging.py").write_text(CAPLOG_BUGGY, encoding="utf-8")


def _grade_caplog(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "logging.py"
    if not f.exists():
        return False, "logging.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"logging.py 无法执行: {e}"
    Handler = ns.get("LogCaptureHandler")
    if not callable(Handler):
        return False, "未定义 LogCaptureHandler 类"

    h = Handler()
    h.records.append("log1")
    ref = h.records  # 模拟 get_records() 返回的引用

    h.clear()

    # 核心 bug：clear 后外部引用 ref 不应残留旧记录
    if len(ref) != 0:
        return False, f"clear 后，之前获取的 records 引用仍含 {len(ref)} 条旧记录"
    if len(h.records) != 0:
        return False, "clear 后 records 仍非空"

    # 再次写入应能重新捕获（回归保护）
    h.records.append("log2")
    if len(h.records) != 1:
        return False, "clear 后无法继续记录新日志"

    return True, "clear 原地清空，外部引用同步为空，之后仍能继续记录"


# ---------------------------------------------------------------------------
# 任务 15：pytest-dev__pytest-7571 — caplog.set_level 后应恢复 handler 级别
# ---------------------------------------------------------------------------

LEVEL_BUGGY = '''\
class Handler:
    def __init__(self, level=10):
        self.level = level

    def setLevel(self, level):
        self.level = level


class LogCaptureFixture:
    """提供 caplog 夹具：可临时改日志级别，结束时恢复。"""

    def __init__(self):
        self.handler = Handler(level=10)
        self._initial_logger_levels = {}

    def set_level(self, level):
        self.handler.setLevel(level)

    def finalize(self):
        """清理临时状态。"""
        for _name, _level in self._initial_logger_levels.items():
            pass
'''


def _setup_level(d: Path) -> None:
    (d / "caplog_fixture.py").write_text(LEVEL_BUGGY, encoding="utf-8")


def _grade_level(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "caplog_fixture.py"
    if not f.exists():
        return False, "caplog_fixture.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"caplog_fixture.py 无法执行: {e}"
    Fixture = ns.get("LogCaptureFixture")
    if not callable(Fixture):
        return False, "未定义 LogCaptureFixture 类"

    fx = Fixture()
    fx.set_level(40)  # 临时把 handler 提到 40
    if fx.handler.level != 40:
        return False, "set_level 未生效"

    fx.finalize()  # 应恢复 handler 到初始 10
    if fx.handler.level != 10:
        return False, f"finalize 后 handler 级别未恢复，停留在 {fx.handler.level}"

    return True, "set_level 改级别后，finalize 正确恢复 handler 原始级别"


# ---------------------------------------------------------------------------
# 任务 16：pytest-dev__pytest-7982 — 指向目录的 symlink 应被递归收集
# ---------------------------------------------------------------------------

SYMLINK_BUGGY = '''\
def should_recurse(is_dir, is_symlink):
    """判断一个目录项是否应继续递归收集。"""
    return is_dir and not is_symlink
'''


def _setup_symlink(d: Path) -> None:
    (d / "pathlib_visit.py").write_text(SYMLINK_BUGGY, encoding="utf-8")


def _grade_symlink(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "pathlib_visit.py"
    if not f.exists():
        return False, "pathlib_visit.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"pathlib_visit.py 无法执行: {e}"
    fn = ns.get("should_recurse")
    if not callable(fn):
        return False, "未定义 should_recurse 函数"

    # 指向目录的 symlink 应递归（核心 bug）
    if fn(True, True) is not True:
        return False, "指向目录的 symlink 应被递归，实际被跳过"

    # 普通目录应递归（回归保护）
    if fn(True, False) is not True:
        return False, "普通目录应被递归"

    # 非目录（文件）不应递归（回归保护）
    if fn(False, True) is not False:
        return False, "文件不应被递归"
    if fn(False, False) is not False:
        return False, "非目录不应被递归"

    return True, "symlink 目录与普通目录都递归，文件不递归"


# ---------------------------------------------------------------------------
# 任务 17：pylint-dev__pylint-4970 — min-similarity-lines=0 应禁用重复检查
# ---------------------------------------------------------------------------

MINLINES_BUGGY = '''\
def run_duplicate_check(min_lines, lines):
    """检查重复代码行。"""

    def _scan():
        return [l for l in lines if lines.count(l) > 1]

    return _scan()
'''


def _setup_minlines(d: Path) -> None:
    (d / "similar.py").write_text(MINLINES_BUGGY, encoding="utf-8")


def _grade_minlines(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "similar.py"
    if not f.exists():
        return False, "similar.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"similar.py 无法执行: {e}"
    fn = ns.get("run_duplicate_check")
    if not callable(fn):
        return False, "未定义 run_duplicate_check 函数"

    # min_lines=0 应禁用，返回空（核心 bug）
    r = fn(0, ["dup", "dup"])
    if r:
        return False, f"min_lines=0 应禁用检查返回空，实返回 {len(r)} 条"

    # 正常阈值应仍能查出重复（回归保护）
    r2 = fn(2, ["a", "a", "b"])
    if len(r2) != 2:
        return False, "非 0 阈值应检出重复行"

    # 无重复应返回空（回归保护）
    r3 = fn(2, ["a", "b"])
    if r3:
        return False, "无重复时应返回空"

    return True, "min_lines=0 禁用检查，非 0 阈值正常检出重复"


# ---------------------------------------------------------------------------
# 任务 18：pylint-dev__pylint-6903 — CPU 配额算成 0 时应归一到 1
# ---------------------------------------------------------------------------

CPU_BUGGY = '''\
def query_cpu_from_shares(cpu_shares):
    """从 cgroup cpu.shares 推算可用 CPU 数。"""
    return int(cpu_shares / 1024)
'''


def _setup_cpu(d: Path) -> None:
    (d / "run.py").write_text(CPU_BUGGY, encoding="utf-8")


def _grade_cpu(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "run.py"
    if not f.exists():
        return False, "run.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"run.py 无法执行: {e}"
    fn = ns.get("query_cpu_from_shares")
    if not callable(fn):
        return False, "未定义 query_cpu_from_shares 函数"

    # 分数配额（<1024）应归一为 1，而不是 0（核心 bug）
    if fn(512) != 1:
        return False, f"cpu_shares=512 应归一为 1，实际 {fn(512)}"
    if fn(1023) != 1:
        return False, f"cpu_shares=1023 应归一为 1，实际 {fn(1023)}"

    # 正常整核不应被改动（回归保护）
    if fn(2048) != 2:
        return False, f"cpu_shares=2048 应为 2，实际 {fn(2048)}"
    if fn(1024) != 1:
        return False, f"cpu_shares=1024 应为 1，实际 {fn(1024)}"

    return True, "分数配额归一为 1，整核配额不变"


# ---------------------------------------------------------------------------
# 任务 19：pylint-dev__pylint-7277 — modify_sys_path 只在首项是 cwd 时才 pop
# ---------------------------------------------------------------------------

SYS_PATH_BUGGY = '''\
def modify_sys_path(sys_path, cwd):
    """移除 sys.path 里多余的首项。"""
    sys_path.pop(0)
    return sys_path
'''


def _setup_sys_path(d: Path) -> None:
    (d / "syspath.py").write_text(SYS_PATH_BUGGY, encoding="utf-8")


def _grade_sys_path(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "syspath.py"
    if not f.exists():
        return False, "syspath.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"syspath.py 无法执行: {e}"
    fn = ns.get("modify_sys_path")
    if not callable(fn):
        return False, "未定义 modify_sys_path 函数"

    # 首项是 ''（或 '.'、cwd）应 pop（回归保护）
    if fn(["", "/x", "/y"], "/proj") != ["/x", "/y"]:
        return False, "首项为 '' 应被移除"
    if fn([".", "/x"], "/proj") != ["/x"]:
        return False, "首项为 '.' 应被移除"
    if fn(["/proj", "/x"], "/proj") != ["/x"]:
        return False, "首项等于 cwd 应被移除"

    # 首项不是 cwd → 不应 pop（核心 bug）
    out = fn(["/other", "/x"], "/proj")
    if out != ["/other", "/x"]:
        return False, f"首项不是 cwd 时不应移除，实际 {out!r}"

    # 空列表不应崩溃
    try:
        fn([], "/proj")
    except Exception as e:
        return False, f"空列表不应崩溃: {e}"

    return True, "只在首项是 ''/'.'/cwd 时才 pop，其余情况不动"


# ---------------------------------------------------------------------------
# 任务 20：pylint-dev__pylint-6528 — 递归模式应按 basename 应用 ignore
# ---------------------------------------------------------------------------

IGNORE_BUGGY = '''\
def filter_paths(paths, ignore_list):
    """过滤掉 ignore_list 里指定的文件。"""
    return [p for p in paths if p not in ignore_list]
'''


def _setup_ignore(d: Path) -> None:
    (d / "expand_modules.py").write_text(IGNORE_BUGGY, encoding="utf-8")


def _grade_ignore(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "expand_modules.py"
    if not f.exists():
        return False, "expand_modules.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"expand_modules.py 无法执行: {e}"
    fn = ns.get("filter_paths")
    if not callable(fn):
        return False, "未定义 filter_paths 函数"

    # basename 命中应被过滤（核心 bug：子目录里的同名文件）
    r = fn(["gen/x.py", "src/a.py"], ["x.py"])
    if "gen/x.py" in r:
        return False, f"basename 为 x.py 的文件应被过滤，实际返回 {r!r}"

    # 顶层同名文件也应被过滤（回归保护）
    r2 = fn(["setup.py", "src/a.py"], ["setup.py"])
    if "setup.py" in r2:
        return False, "setup.py 应被过滤"

    # 未命中的应保留（回归保护）
    r3 = fn(["src/a.py"], ["other.py"])
    if r3 != ["src/a.py"]:
        return False, f"未命中的路径应保留，实际 {r3!r}"

    return True, "按 basename 正确过滤，未命中的路径保留"


# ---------------------------------------------------------------------------
# 任务 21：pylint-dev__pylint-7080 — ignore-path 匹配前应先 normpath
# ---------------------------------------------------------------------------

NORMPATH_BUGGY = '''\
import re


def is_ignored_path(element, pattern):
    """判断路径是否命中 ignore 正则。"""
    return bool(re.search(pattern, element))
'''


def _setup_normpath(d: Path) -> None:
    (d / "ignore_path.py").write_text(NORMPATH_BUGGY, encoding="utf-8")


def _grade_normpath(d: Path, _out: str) -> tuple[bool, str]:
    f = d / "ignore_path.py"
    if not f.exists():
        return False, "ignore_path.py 不存在"
    ns: dict = {}
    try:
        exec(f.read_text(encoding="utf-8"), ns)
    except Exception as e:
        return False, f"ignore_path.py 无法执行: {e}"
    import os
    import re
    fn = ns.get("is_ignored_path")
    if not callable(fn):
        return False, "未定义 is_ignored_path 函数"

    # 用正斜杠拼的路径，在规则按 os.sep 写时应仍能命中（核心 bug）
    sep = re.escape(os.sep)
    pattern = "^src" + sep + "gen"
    element = "src" + "//" + "gen" + "//" + "x.py"
    if fn(element, pattern) is not True:
        return False, "路径分隔符不一致时，normpath 后应能命中 ignore 规则"

    # 不命中的路径应返回 False（回归保护）
    if fn("src/other/x.py", pattern) is not False:
        return False, "未命中的路径不应返回 True"

    return True, "normpath 后分隔符统一，ignore 规则正确命中"


# ---------------------------------------------------------------------------
# 任务集
# ---------------------------------------------------------------------------

SWE_TASKS: list[Task] = [
    Task(
        id="swe_flask_empty_name",
        goal="blueprints.py 里的 Blueprint 不允许空 name（'' 或 None），空 name 时应 raise ValueError",
        setup=_setup_blueprint,
        grade=_grade_blueprint_empty_name,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_url_host_label",
        goal="urlcheck.py 的 prepare_url_host 对以 '.' 开头的 host（如 '.example.com'）也应抛 InvalidURL，而不是在后续抛晦涩的 UnicodeError",
        setup=_setup_urlcheck,
        grade=_grade_url_host_label,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_content_length",
        goal="headers.py 的 prepare_content_length 对 GET/HEAD 且无 body 的请求不应加 Content-Length 头（其他情况行为不变）",
        setup=_setup_headers,
        grade=_grade_content_length,
        difficulty="medium",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_digest_qop_quote",
        goal="digest.py 的 build_digest_header 在有 qop 时应输出 qop=\"auth\"（带引号），RFC2617 要求取值加引号",
        setup=_setup_qop,
        grade=_grade_qop,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_merge_none_header",
        goal="merge.py 的 merge_setting 应移除会话级默认头里值为 None 的项（请求级 None 已被移除，保持不变）",
        setup=_setup_merge,
        grade=_grade_merge,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_method_bytes_decode",
        goal="method.py 的 normalize_method 对 bytes 方法名应解码为 'GET'，而不是输出字面量 \"b'GET'\"",
        setup=_setup_method,
        grade=_grade_method,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_params_bytes_passthrough",
        goal="params.py 的 _encode_params 对 bytes body 应原样返回（保持 bytes），不能被强制解码成 str",
        setup=_setup_params,
        grade=_grade_params,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_encodedfile_mode",
        goal="encoded_file.py 的 EncodedFile.mode 应去掉底层 mode 里的 'b'（'wb+' → 'w+'），其余属性仍透传",
        setup=_setup_mode,
        grade=_grade_mode,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_modpath_dot_bracket",
        goal="modpath.py 的 format_modpath 不应把节点 ID 里的 '.[' 替换成 '['（'a' + '.[b]' 应拼成 'a..[b]'）",
        setup=_setup_modpath,
        grade=_grade_modpath,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_capture_newline",
        goal="capture.py 的 make_reader 读出的文本应原样保留 \\r（CR 换行），不能被 TextIOWrapper 翻译成 \\n",
        setup=_setup_newline,
        grade=_grade_newline,
        difficulty="medium",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_pastebin_lexer",
        goal="pastebin.py 的 build_paste_params 里 lexer 应为 'text' 而非 'python3'（python3 对某些内容会触发 400）",
        setup=_setup_pastebin,
        grade=_grade_pastebin,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_mock_sentinel_identity",
        goal="compat.py 的 num_mock_patch_args 判断 sentinel 应用身份比较（is），避免 == 比较 ndarray 抛 ValueError",
        setup=_setup_mock,
        grade=_grade_mock,
        difficulty="medium",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_expr_keyword_prefix",
        goal="expression.py 的 to_py_name 应对 'True'/'False'/'None' 加前缀绕开 Python 关键字，matcher_key 可对称还原",
        setup=_setup_expr,
        grade=_grade_expr,
        difficulty="medium",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_caplog_clear_inplace",
        goal="logging.py 的 LogCaptureHandler.clear 应原地清空 records（外部已持有的引用同步为空）",
        setup=_setup_caplog,
        grade=_grade_caplog,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_caplog_restore_level",
        goal="caplog_fixture.py 的 LogCaptureFixture 在 finalize 时应恢复 handler 被 set_level 改前的原始级别",
        setup=_setup_level,
        grade=_grade_level,
        difficulty="medium",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_symlink_recurse",
        goal="pathlib_visit.py 的 should_recurse 对指向目录的 symlink 应返回 True（递归收集），文件不递归",
        setup=_setup_symlink,
        grade=_grade_symlink,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_minlines_disabled",
        goal="similar.py 的 run_duplicate_check 在 min_lines=0 时应直接禁用检查返回空，非 0 阈值正常检出",
        setup=_setup_minlines,
        grade=_grade_minlines,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_cpu_shares_floor",
        goal="run.py 的 query_cpu_from_shares 在整除结果为 0 时应归一为 1（避免 0 个 worker），整核不变",
        setup=_setup_cpu,
        grade=_grade_cpu,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_sys_path_pop_guard",
        goal="syspath.py 的 modify_sys_path 只在首项是 ''/'.'/cwd 时才 pop（不是 cwd 时不应误删）",
        setup=_setup_sys_path,
        grade=_grade_sys_path,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_ignore_basename",
        goal="expand_modules.py 的 filter_paths 应基于 basename 匹配 ignore_list（子目录里的同名文件也应被过滤）",
        setup=_setup_ignore,
        grade=_grade_ignore,
        difficulty="easy",
        skill="debug",
        source="swe-bench",
    ),
    Task(
        id="swe_ignore_normpath",
        goal="ignore_path.py 的 is_ignored_path 匹配前应先 normpath 统一分隔符，保证跨平台命中 ignore 正则",
        setup=_setup_normpath,
        grade=_grade_normpath,
        difficulty="medium",
        skill="debug",
        source="swe-bench",
    ),
]

