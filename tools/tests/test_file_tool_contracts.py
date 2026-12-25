from importlib import import_module
from pathlib import Path

import pytest

from tools.builtins.find import find
from tools.builtins.grep import grep
from tools.builtins.write import write_file
from tools.executor import ToolCall, ToolExecutor


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_write_keeps_existing_newlines_and_reports_noop(tmp_path, ending):
    path = tmp_path / "a.py"
    path.write_bytes(b"x = 1" + ending)
    assert "No changes" in write_file("a.py", "x = 1\n", cwd=str(tmp_path))
    assert path.read_bytes() == b"x = 1" + ending
    write_file("a.py", "x = 2\n", cwd=str(tmp_path))
    assert path.read_bytes() == b"x = 2" + ending
    write_file("new.py", "x = 3\n", cwd=str(tmp_path))
    assert (tmp_path / "new.py").read_bytes() == b"x = 3\n"


def test_read_footer_survives_executor_limit_and_long_lines_continue(tmp_path):
    target = tmp_path / "long.txt"
    target.write_text("a" * 16000 + "\nnext\n", encoding="utf-8")
    executor = ToolExecutor()
    first = executor.execute(ToolCall("first", "read", {"path": str(target)}))
    assert "column=" in first.content and not first.metadata.get("truncated")
    second = executor.execute(ToolCall("second", "read", {
        "path": str(target), "offset": first.metadata["next_offset"], "column": first.metadata["next_column"],
    }))
    assert first.content.split("\n\n", 1)[0] + second.content == "a" * 16000 + "\nnext\n"


def test_find_recurses_without_a_platform_dependency(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "models.py").touch()
    for pattern in ("*.py", "**/*.py", "src/*.py"):
        assert find(pattern, cwd=str(tmp_path)) == str(Path("src/models.py"))


@pytest.mark.parametrize("fallback", [False, True])
def test_grep_limit_is_global_on_both_backends(tmp_path, monkeypatch, fallback):
    import shutil

    module = import_module("tools.builtins.grep")
    if fallback:
        def missing(*args):
            raise FileNotFoundError("rg unavailable")
        monkeypatch.setattr(module, "_grep_rg", missing)
    elif not shutil.which("rg"):
        pytest.skip("ripgrep unavailable")
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_bytes(b"needle\nneedle\n")
    result = grep("needle", limit=1, cwd=str(tmp_path)).splitlines()
    assert len(result) == 2 and result[0].endswith(":1:needle")
    assert "limit reached" in result[1]
