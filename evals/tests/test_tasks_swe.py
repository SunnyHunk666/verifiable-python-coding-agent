"""tasks_swe.py 的单元测试 —— 验证 SWE 提炼任务的判分器。

每个任务都在「bug 态（应判失败）」和「修复态（应判通过）」下验证判分器正确。
修复态代码（答案）只写在这里，不泄漏到任务定义里。
"""

from tasks_swe import SWE_TASKS

_SWE = {t.id: t for t in SWE_TASKS}


# ---------------------------------------------------------------------------
# 修复态（答案）
# ---------------------------------------------------------------------------

FIXED_BLUEPRINT = '''\
class Blueprint:
    def __init__(self, name, import_name, url_prefix=None):
        self.name = name
        self.import_name = import_name
        self.url_prefix = url_prefix
        if not name:
            raise ValueError("'name' may not be empty.")
        if "." in name:
            raise ValueError("'name' may not contain a dot '.' character.")
'''

FIXED_URLCHECK = '''\
class InvalidURL(ValueError):
    pass


def prepare_url_host(host):
    if host.startswith(('*', '.')):
        raise InvalidURL('URL has an invalid label.')
    labels = host.split('.')
    if any(not lbl for lbl in labels):
        raise UnicodeError("label empty or too long")
    return host
'''

FIXED_HEADERS = '''\
def prepare_content_length(method, body):
    headers = {}
    if hasattr(body, 'seek') and hasattr(body, 'tell'):
        body.seek(0, 2)
        headers['Content-Length'] = str(body.tell())
        body.seek(0, 0)
    elif body is not None:
        headers['Content-Length'] = str(len(body))
    elif method not in ('GET', 'HEAD'):
        headers['Content-Length'] = '0'
    return headers
'''


# ---------------------------------------------------------------------------
# 任务集元数据
# ---------------------------------------------------------------------------

def test_three_swe_tasks():
    assert len(SWE_TASKS) == 21
    assert all(t.source == "swe-bench" for t in SWE_TASKS)
    ids = [t.id for t in SWE_TASKS]
    assert len(ids) == len(set(ids))


# ---------------------------------------------------------------------------
# swe_flask_empty_name
# ---------------------------------------------------------------------------

def test_blueprint_fail_on_buggy(tmp_path):
    t = _SWE["swe_flask_empty_name"]
    t.setup(tmp_path)
    passed, reason = t.grade(tmp_path, "")
    assert passed is False
    assert "空 name" in reason


def test_blueprint_pass_after_fix(tmp_path):
    t = _SWE["swe_flask_empty_name"]
    t.setup(tmp_path)
    (tmp_path / "blueprints.py").write_text(FIXED_BLUEPRINT, encoding="utf-8")
    passed, reason = t.grade(tmp_path, "")
    assert passed, reason


# ---------------------------------------------------------------------------
# swe_url_host_label
# ---------------------------------------------------------------------------

def test_url_host_fail_on_buggy(tmp_path):
    t = _SWE["swe_url_host_label"]
    t.setup(tmp_path)
    passed, reason = t.grade(tmp_path, "")
    assert passed is False
    assert "UnicodeError" in reason


def test_url_host_pass_after_fix(tmp_path):
    t = _SWE["swe_url_host_label"]
    t.setup(tmp_path)
    (tmp_path / "urlcheck.py").write_text(FIXED_URLCHECK, encoding="utf-8")
    passed, reason = t.grade(tmp_path, "")
    assert passed, reason


# ---------------------------------------------------------------------------
# swe_content_length
# ---------------------------------------------------------------------------

def test_content_length_fail_on_buggy(tmp_path):
    t = _SWE["swe_content_length"]
    t.setup(tmp_path)
    passed, reason = t.grade(tmp_path, "")
    assert passed is False
    assert "GET" in reason


def test_content_length_pass_after_fix(tmp_path):
    t = _SWE["swe_content_length"]
    t.setup(tmp_path)
    (tmp_path / "headers.py").write_text(FIXED_HEADERS, encoding="utf-8")
    passed, reason = t.grade(tmp_path, "")
    assert passed, reason


# ---------------------------------------------------------------------------
# 新增 18 个任务的修复态（答案）
# ---------------------------------------------------------------------------

FIXED_QOP = '''\
def build_digest_header(entdig, qop, ncvalue, cnonce):
    base = "Digest "
    if entdig:
        base += ', digest="%s"' % entdig
    if qop:
        base += ', qop="auth", nc=%s, cnonce="%s"' % (ncvalue, cnonce)
    return base
'''

FIXED_MERGE = '''\
def merge_setting(request_setting, session_setting):
    merged = {k: v for k, v in session_setting.items() if v is not None}
    for k, v in request_setting.items():
        if v is None:
            merged.pop(k, None)
        else:
            merged[k] = v
    return merged
'''

FIXED_METHOD = '''\
def normalize_method(method):
    if isinstance(method, bytes):
        return method.decode("utf-8")
    return method
'''

FIXED_PARAMS = '''\
def _encode_params(data):
    if isinstance(data, (str, bytes)):
        return data
    if hasattr(data, "read"):
        return data
    return data
'''

FIXED_MODE = '''\
class EncodedFile:
    def __init__(self, buffer):
        self.buffer = buffer

    def __getattr__(self, name):
        value = getattr(object.__getattribute__(self, "buffer"), name)
        if name == "mode":
            return value.replace("b", "")
        return value
'''

FIXED_MODPATH = '''\
def format_modpath(parts):
    return ".".join(parts)
'''

FIXED_NEWLINE = '''\
import io


def make_reader(raw_buffer):
    return io.TextIOWrapper(
        raw_buffer,
        encoding="utf-8",
        errors="replace",
        write_through=True,
        newline="",
    )
'''

FIXED_PASTEBIN = '''\
def build_paste_params(contents):
    return {
        "code": contents,
        "lexer": "text",
        "expiry": "1week",
    }
'''

FIXED_MOCK = '''\
class Patching:
    def __init__(self, attribute_name, new):
        self.attribute_name = attribute_name
        self.new = new


def num_mock_patch_args(patchings, default_sentinel):
    return len(
        [p for p in patchings if not p.attribute_name and p.new is default_sentinel]
    )
'''

FIXED_EXPR = '''\
_PREFIX = "@"


def to_py_name(ident):
    if ident in ("True", "False", "None"):
        return _PREFIX + ident
    return ident


def matcher_key(key):
    if key.startswith(_PREFIX):
        return key[len(_PREFIX):]
    return key
'''

FIXED_CAPLOG = '''\
class LogCaptureHandler:
    def __init__(self):
        self.records = []

    def reset(self):
        del self.records[:]

    def clear(self):
        self.reset()
'''

FIXED_LEVEL = '''\
class Handler:
    def __init__(self, level=10):
        self.level = level

    def setLevel(self, level):
        self.level = level


class LogCaptureFixture:
    def __init__(self):
        self.handler = Handler(level=10)
        self._initial_handler_level = self.handler.level

    def set_level(self, level):
        self.handler.setLevel(level)

    def finalize(self):
        self.handler.setLevel(self._initial_handler_level)
'''

FIXED_SYMLINK = '''\
def should_recurse(is_dir, is_symlink):
    return is_dir
'''

FIXED_MINLINES = '''\
def run_duplicate_check(min_lines, lines):
    if min_lines == 0:
        return []
    return [l for l in lines if lines.count(l) > 1]
'''

FIXED_CPU = '''\
def query_cpu_from_shares(cpu_shares):
    return max(int(cpu_shares / 1024), 1)
'''

FIXED_SYS_PATH = '''\
def modify_sys_path(sys_path, cwd):
    if sys_path and sys_path[0] in ("", ".", cwd):
        sys_path.pop(0)
    return sys_path
'''

FIXED_IGNORE = '''\
import os


def filter_paths(paths, ignore_list):
    return [p for p in paths if os.path.basename(p) not in ignore_list]
'''

FIXED_NORMPATH = '''\
import os
import re


def is_ignored_path(element, pattern):
    element = os.path.normpath(element)
    return bool(re.search(pattern, element))
'''


# ---------------------------------------------------------------------------
# 新增任务：fail（bug 态应判失败）/ pass（修复态应判通过）双态参数化测试
# ---------------------------------------------------------------------------

_NEW_CASES = [
    ("swe_digest_qop_quote", "digest.py", FIXED_QOP),
    ("swe_merge_none_header", "merge.py", FIXED_MERGE),
    ("swe_method_bytes_decode", "method.py", FIXED_METHOD),
    ("swe_params_bytes_passthrough", "params.py", FIXED_PARAMS),
    ("swe_encodedfile_mode", "encoded_file.py", FIXED_MODE),
    ("swe_modpath_dot_bracket", "modpath.py", FIXED_MODPATH),
    ("swe_capture_newline", "capture.py", FIXED_NEWLINE),
    ("swe_pastebin_lexer", "pastebin.py", FIXED_PASTEBIN),
    ("swe_mock_sentinel_identity", "compat.py", FIXED_MOCK),
    ("swe_expr_keyword_prefix", "expression.py", FIXED_EXPR),
    ("swe_caplog_clear_inplace", "logging.py", FIXED_CAPLOG),
    ("swe_caplog_restore_level", "caplog_fixture.py", FIXED_LEVEL),
    ("swe_symlink_recurse", "pathlib_visit.py", FIXED_SYMLINK),
    ("swe_minlines_disabled", "similar.py", FIXED_MINLINES),
    ("swe_cpu_shares_floor", "run.py", FIXED_CPU),
    ("swe_sys_path_pop_guard", "syspath.py", FIXED_SYS_PATH),
    ("swe_ignore_basename", "expand_modules.py", FIXED_IGNORE),
    ("swe_ignore_normpath", "ignore_path.py", FIXED_NORMPATH),
]

import pytest


@pytest.mark.parametrize("task_id,fname,fixed", _NEW_CASES)
def test_swe_fail_on_buggy(tmp_path, task_id, fname, fixed):
    t = _SWE[task_id]
    t.setup(tmp_path)
    passed, reason = t.grade(tmp_path, "")
    assert passed is False, reason


@pytest.mark.parametrize("task_id,fname,fixed", _NEW_CASES)
def test_swe_pass_after_fix(tmp_path, task_id, fname, fixed):
    t = _SWE[task_id]
    t.setup(tmp_path)
    (tmp_path / fname).write_text(fixed, encoding="utf-8")
    passed, reason = t.grade(tmp_path, "")
    assert passed, reason
