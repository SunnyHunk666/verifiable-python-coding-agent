"""Conservative lexical boundary between workspace paths and qualified names.

A dotted Python name is not a file merely because it contains a dot. Known
file suffixes and explicit relative path components are accepted; unknown
bare suffixes require adjacent, original file/path wording.
"""
import re

CODE_SUFFIXES = (
    'py', 'pyi', 'js', 'jsx', 'ts', 'tsx', 'java', 'go', 'rs', 'c', 'cc',
    'cpp', 'h', 'hpp', 'rb', 'php', 'cs', 'kt', 'swift', 'sh', 'ps1',
    'yaml', 'yml', 'toml', 'json', 'md', 'txt', 'sql', 'html', 'css',
)
FILE_SUFFIXES = (*CODE_SUFFIXES, 'ini', 'cfg', 'conf', 'csv', 'tsv', 'jsonl', 'rst', 'xml', 'log', 'lock', 'bak', 'orig', 'old', 'backup')
PATH_START = r'(?<![\w./\\-])'
PATH_END = r"""(?![\w/\\-]|\.(?!$|[\s)\]}"'”’]))"""
# Preserve whole compound extensions, e.g. io.py.bak; do not accept a
# known-suffix prefix of pkg.py.symbol. Slash paths are explicit.
_BARE = r"[\w-]+(?:\.[A-Za-z][A-Za-z0-9]*)*"
_DOTTED = r"[\w-]+(?:\.[A-Za-z][A-Za-z0-9]*)+"
_SUFFIX = "|".join(FILE_SUFFIXES)
FILE_PATTERN = rf"(?:(?:[\w.-]+/)+{_DOTTED}|{_BARE}\.(?i:{_SUFFIX})(?:\.(?i:bak|orig|old|backup|copy|tmp))*)"
FILE_TOKEN = re.compile(FILE_PATTERN, re.ASCII)
_DOTTED_TOKEN = re.compile(_DOTTED, re.ASCII)
SYMBOL_PATTERN = r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*"


def is_symbol_operand(value: str, quote: str = "") -> bool:
    """An identifier or qualified name, but not a cited workspace path."""
    return bool(re.fullmatch(SYMBOL_PATTERN, value) and not is_file_operand(value, quote))


def is_file_operand(value: str, quote: str = "") -> bool:
    if not _DOTTED_TOKEN.fullmatch(value):
        return bool(FILE_TOKEN.fullmatch(value))
    # Explicitly naming a file allows an uncommon extension; merely naming
    # a standard API (csv.reader, pathlib.Path, os.path.join) does not.
    token = rf"{PATH_START}`?{re.escape(value)}`?{PATH_END}"
    cue = rf"(?:文件(?:路径)?|路径|\bfile\b|\bpath\b)\s*[:：]?\s*{token}|{token}\s*(?:文件(?:路径)?|\bfile\b)"
    if re.search(cue, quote, re.ASCII | re.I):
        return True
    # A suffix can collide with an attribute (math.log). A directly cited
    # call or explicit function/API noun is stronger evidence than spelling.
    api = rf"{token}\s*(?:\(|函数|方法|\bAPI\b)|(?:标准库|库函数|\bfunction\b|\bmethod\b|\bAPI\b)\s*{token}"
    return bool(FILE_TOKEN.fullmatch(value) and not re.search(api, quote, re.ASCII | re.I))
