from pathlib import Path

import pytest

from tools.verification.pytest_output_hints import output_hints


def source(options='"-rX"', patterns='"XPASS *test_example*", "*expected reason*"'):
    return f'''def test_example(pytester):
    pytester.makepyfile("""
        import pytest
        @pytest.mark.xfail(reason="expected reason")
        def test_example(): pass
    """)
    result = pytester.runpytest({options})
    result.assert_outcomes(xpassed=1)
    assert result.ret == 0
    result.stdout.fnmatch_lines([{patterns}])
'''


@pytest.mark.parametrize(("options", "patterns", "codes"), [
    ('"-r", "x"', '"XPASS *"', ["report_flag"]),
    ('"-q", "-ra"', '"FAILED *"', []),
    ('"-rANx"', '"FAILED *"', ["report_flag"]),
    ('"-rF"', '"FAILED *"', []),
    ('"-rX"', '"*XPASS *", "*expected reason*"', ["separate_reason_line"]),
    ('"-rX"', '"*XPASS *expected reason*"', []),
    ('"-rx"', '"XFAIL *", "*expected reason*"', []),
    ('"-rX"', '"XPASS *", "unrelated required line"', []),
    ('"-rx"', '"*XPASS(strict)*"', []),
    ('"-rx"', 'some_variable', []),
    ('"-r" + selected', '"FAILED *"', []),
    ('"-r x"', '"FAILED *"', []),
    ('', '"FAILED *"', []),
])
def test_literal_report_selection(tmp_path, options, patterns, codes):
    path = tmp_path / "test_output.py"
    path.write_text(source(options, patterns), encoding="utf-8")
    assert [h["code"] for h in output_hints(tmp_path, [path])] == codes


@pytest.mark.parametrize("modified", [
    source().replace("assert result.ret == 0", "result = other_runner()"),
    source().replace("result.assert_outcomes", "other.assert_outcomes"),
    source().replace("pytester.runpytest", "another.runpytest"),
    source().replace("def test_example(pytester)", "def test_example(other)"),
    source().replace("def test_example(", "invalid syntax("),
])
def test_unsupported_source_is_silent(tmp_path, modified):
    (tmp_path / "test_output.py").write_text(modified, encoding="utf-8")
    assert output_hints(tmp_path, ["test_output.py", "missing.py"]) == []


def test_file_scope_and_size_limits(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text(source(), encoding="utf-8")
    (repo / "large.py").write_text(source() + "#" * (128 * 1024), encoding="utf-8")
    assert output_hints(repo, [Path("..") / outside.name, "large.py"]) == []
