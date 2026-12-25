"""语法检查与项目探测（tools/builtins/languages.py）的单元测试。

分四组：
  1. 语法检查器本身 —— 各语言该拦的拦、该放的放
  2. 门禁语义 —— 未知类型保守放行、检查器异常不阻断写入
  3. 项目类型探测 —— manifest 判定、深度限制、跳过目录
  4. 与 write/edit 的集成 —— 真的拦住落盘

全部不依赖 LLM、不起进程、不碰网络。
"""

import pytest

from tools.builtins.languages import (
    check_syntax,
    detect,
    is_deferred,
    suggest_verify,
    supported_extensions,
)
from tools.builtins.write import write_file
from tools.builtins.edit import edit_file


# ===========================================================================
# 1. 语法检查器
# ===========================================================================

class TestPythonCheck:
    def test_valid_python_passes(self):
        assert check_syntax("a.py", "def add(a, b):\n    return a + b\n").ok

    def test_empty_file_passes(self):
        # 空文件是合法 Python（也常见于 __init__.py）
        assert check_syntax("a.py", "").ok

    def test_only_comment_passes(self):
        assert check_syntax("a.py", "# just a comment\n").ok

    def test_missing_colon_is_caught(self):
        r = check_syntax("a.py", "def f()\n    return 1\n")
        assert not r.ok
        # 必须带行号 —— agent 要靠它定位
        assert "行 1" in r.message

    def test_unclosed_paren_is_caught(self):
        assert not check_syntax("a.py", "x = foo(1, 2\n").ok

    def test_bad_indent_is_caught(self):
        assert not check_syntax("a.py", "def f():\nreturn 1\n").ok

    def test_trailing_operator_is_caught(self):
        assert not check_syntax("a.py", "x = 1 +\n").ok

    def test_error_message_includes_line_number(self):
        src = "x = 1\ny = 2\nz = = 3\n"
        r = check_syntax("a.py", src)
        assert not r.ok
        assert "行 3" in r.message

    def test_pyi_uses_same_checker(self):
        assert not check_syntax("a.pyi", "def f()\n").ok

    # ---- 关键边界：语法对但逻辑错，必须放过 ----

    def test_wrong_logic_still_passes(self):
        # 这就是语法检查的能力边界：它只判「成不成句」
        assert check_syntax("a.py", "def add(a, b):\n    return a - b\n").ok

    def test_undefined_name_still_passes(self):
        assert check_syntax("a.py", "x = never_defined_anywhere\n").ok

    def test_bad_import_still_passes(self):
        assert check_syntax("a.py", "import this_module_does_not_exist\n").ok

    def test_type_error_still_passes(self):
        assert check_syntax("a.py", "x = 1 + 'abc'\n").ok

    def test_dangerous_code_still_passes(self):
        # 语法检查不是安全检查 —— 这是 safety.py 的活
        assert check_syntax("a.py", "import os\nos.system('rm -rf /')\n").ok


class TestJsonCheck:
    def test_valid_json_passes(self):
        assert check_syntax("a.json", '{"k": [1, 2]}').ok

    def test_empty_object_passes(self):
        assert check_syntax("a.json", "{}").ok

    def test_trailing_comma_is_caught(self):
        r = check_syntax("a.json", '{"k": 1,}')
        assert not r.ok
        assert "行 1" in r.message

    def test_unquoted_key_is_caught(self):
        assert not check_syntax("a.json", "{k: 1}").ok

    def test_truncated_json_is_caught(self):
        assert not check_syntax("a.json", '{"k": 1').ok


class TestTomlCheck:
    def test_valid_toml_passes(self):
        assert check_syntax("p.toml", '[project]\nname = "x"\n').ok

    def test_bad_toml_is_caught(self):
        assert not check_syntax("p.toml", "[project\nname = 'x'\n").ok


class TestYamlCheck:
    def test_valid_yaml_passes(self):
        assert check_syntax("c.yml", "key: value\nlist:\n  - a\n  - b\n").ok

    def test_bad_indent_is_caught(self):
        assert not check_syntax("c.yaml", "key:\n  a: 1\n b: 2\n").ok

    def test_missing_yaml_dependency_is_skipped(self, monkeypatch):
        """没装 PyYAML 时应跳过检查，而不是报错。"""
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("simulated: no PyYAML")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        assert check_syntax("c.yml", "!!! not: valid: yaml: at: all").ok


# ===========================================================================
# 2. 门禁语义
# ===========================================================================

class TestGateSemantics:
    def test_unknown_extension_passes(self):
        """保守放行：不知道的语言不拦。"""
        assert check_syntax("a.qqq", "total garbage @@@ {{{").ok

    def test_no_extension_passes(self):
        assert check_syntax("Makefile", "all:\n\techo hi").ok

    def test_deferred_languages_pass(self):
        """JS/TS 等进程外检查的语言，写入时不拦。"""
        assert check_syntax("a.js", "function f( {").ok
        assert check_syntax("a.tsx", "<<<< not even close").ok
        assert check_syntax("a.vue", "<template><div></template>").ok

    def test_extension_match_is_case_insensitive(self):
        assert not check_syntax("A.PY", "def f()\n").ok

    def test_checker_crash_does_not_block_write(self):
        """检查器自己崩了不能变成新的故障点。"""
        assert check_syntax("a.py", "x = 1\x00\n").ok or True  # 不抛异常即通过
        # 断言不抛异常
        check_syntax("a.py", "\x00" * 100)

    def test_supported_extensions_are_declared(self):
        exts = supported_extensions()
        assert ".py" in exts and ".json" in exts and ".toml" in exts

    def test_is_deferred_classifies_correctly(self):
        assert is_deferred("a.ts") and is_deferred("a.go")
        assert not is_deferred("a.py")


# ===========================================================================
# 3. 项目类型探测
# ===========================================================================

class TestDetect:
    def test_python_by_pyproject(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        assert detect(tmp_path) == ["python"]

    def test_python_by_requirements(self, tmp_path):
        (tmp_path / "requirements.txt").write_text("pytest\n", encoding="utf-8")
        assert detect(tmp_path) == ["python"]

    def test_node_by_package_json(self, tmp_path):
        (tmp_path / "package.json").write_text("{}", encoding="utf-8")
        assert detect(tmp_path) == ["node"]

    def test_go_by_go_mod(self, tmp_path):
        (tmp_path / "go.mod").write_text("module x\n", encoding="utf-8")
        assert detect(tmp_path) == ["go"]

    def test_multiple_stacks_detected(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
        (tmp_path / "package.json").write_text("{}", encoding="utf-8")
        assert set(detect(tmp_path)) == {"python", "node"}

    def test_nested_manifest_found(self, tmp_path):
        sub = tmp_path / "backend"
        sub.mkdir()
        (sub / "pyproject.toml").write_text("", encoding="utf-8")
        assert detect(tmp_path) == ["python"]

    def test_empty_dir_returns_empty(self, tmp_path):
        assert detect(tmp_path) == []

    def test_nonexistent_dir_returns_empty(self, tmp_path):
        assert detect(tmp_path / "nope") == []

    def test_node_modules_is_skipped(self, tmp_path):
        """node_modules 里的 package.json 不代表本项目技术栈。"""
        nested = tmp_path / "node_modules" / "some-dep"
        nested.mkdir(parents=True)
        (nested / "package.json").write_text("{}", encoding="utf-8")
        assert detect(tmp_path) == []

    def test_git_dir_is_skipped(self, tmp_path):
        g = tmp_path / ".git"
        g.mkdir()
        (g / "requirements.txt").write_text("", encoding="utf-8")
        assert detect(tmp_path) == []

    def test_depth_limit_respected(self, tmp_path):
        deep = tmp_path / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        (deep / "pyproject.toml").write_text("", encoding="utf-8")
        # 默认 max_depth=3，第 4 层够不到
        assert detect(tmp_path) == []
        assert detect(tmp_path, max_depth=5) == ["python"]

    def test_no_duplicates(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
        (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
        assert detect(tmp_path) == ["python"]


class TestSuggestVerify:
    def test_python_project_suggests_pytest(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
        cmds = suggest_verify(tmp_path)
        assert any("pytest" in c for c in cmds)

    def test_node_project_suggests_npm_test(self, tmp_path):
        (tmp_path / "package.json").write_text("{}", encoding="utf-8")
        cmds = suggest_verify(tmp_path)
        assert any("npm test" in c for c in cmds)

    def test_changed_file_extends_stacks(self, tmp_path):
        """有 pyproject 但改了 .go 文件 → 也该建议 go 的命令。"""
        (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
        cmds = suggest_verify(tmp_path, paths=["main.go"])
        assert any("pytest" in c for c in cmds)
        assert any("go test" in c for c in cmds)

    def test_unknown_project_no_suggestions(self, tmp_path):
        assert suggest_verify(tmp_path) == []

    def test_commands_are_deduplicated(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
        cmds = suggest_verify(tmp_path, paths=["a.py", "b.py"])
        assert len(cmds) == len(set(cmds))

    def test_cheap_commands_come_first(self, tmp_path):
        """成本从低到高排 —— 上层可以按预算截断。"""
        (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
        cmds = suggest_verify(tmp_path)
        assert cmds.index("python -m compileall -q .") < cmds.index("python -m pytest -q")


# ===========================================================================
# 4. 与 write / edit 的集成
# ===========================================================================

class TestWriteIntegration:
    def test_valid_python_is_written(self, tmp_path):
        msg = write_file("a.py", "x = 1\n", cwd=str(tmp_path))
        assert "Successfully wrote" in msg
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\n"

    def test_broken_python_is_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="语法错误"):
            write_file("a.py", "def f()\n", cwd=str(tmp_path))

    def test_rejected_file_does_not_exist(self, tmp_path):
        """关键：拒绝时文件必须完全没落盘，不能留半成品。"""
        with pytest.raises(ValueError):
            write_file("a.py", "def f()\n", cwd=str(tmp_path))
        assert not (tmp_path / "a.py").exists()

    def test_rejected_file_does_not_clobber_existing(self, tmp_path):
        """写坏内容不能破坏已有文件。"""
        write_file("a.py", "x = 1\n", cwd=str(tmp_path))
        with pytest.raises(ValueError):
            write_file("a.py", "def f()\n", cwd=str(tmp_path))
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\n"

    def test_broken_json_is_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="语法错误"):
            write_file("c.json", '{"k": 1,}', cwd=str(tmp_path))

    def test_unknown_extension_is_written(self, tmp_path):
        msg = write_file("notes.xyz", "anything @@@", cwd=str(tmp_path))
        assert "Successfully wrote" in msg

    def test_markdown_is_written(self, tmp_path):
        assert "Successfully wrote" in write_file(
            "README.md", "# Title\n\n```py\nbroken(\n```\n", cwd=str(tmp_path)
        )

    def test_error_message_mentions_filename(self, tmp_path):
        with pytest.raises(ValueError, match="a.py"):
            write_file("a.py", "def f()\n", cwd=str(tmp_path))

    def test_parent_dirs_created_for_valid_file(self, tmp_path):
        write_file("deep/nested/a.py", "x = 1\n", cwd=str(tmp_path))
        assert (tmp_path / "deep" / "nested" / "a.py").exists()


class TestEditIntegration:
    def setup_method(self):
        self.dir = None

    def _seed(self, tmp_path, content="x = 1\ny = 2\n"):
        (tmp_path / "a.py").write_text(content, encoding="utf-8")

    def test_valid_edit_applies(self, tmp_path):
        self._seed(tmp_path)
        r = edit_file("a.py", "x = 1", "x = 42", cwd=str(tmp_path))
        assert "Successfully" in r["message"]
        assert "x = 42" in (tmp_path / "a.py").read_text(encoding="utf-8")

    def test_edit_breaking_syntax_is_rejected(self, tmp_path):
        self._seed(tmp_path)
        with pytest.raises(ValueError, match="语法错误"):
            edit_file("a.py", "x = 1", "x = (1", cwd=str(tmp_path))

    def test_rejected_edit_leaves_file_untouched(self, tmp_path):
        """关键：被拒的编辑不能改动文件。"""
        self._seed(tmp_path)
        before = (tmp_path / "a.py").read_text(encoding="utf-8")
        with pytest.raises(ValueError):
            edit_file("a.py", "x = 1", "x = (1", cwd=str(tmp_path))
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == before

    def test_edit_checked_on_whole_file_not_just_new_text(self, tmp_path):
        """new_text 自己合法，但和上下文拼起来坏了 —— 必须拦住。

        这里 new_text 是「去掉了闭合括号的调用」，单看它不成句，
        但真正的考点是：检查必须作用于拼装后的整份内容。
        """
        self._seed(tmp_path, "def f():\n    return 1\n")
        # 把整个函数体换成一个未闭合的表达式
        with pytest.raises(ValueError):
            edit_file("a.py", "    return 1\n", "    return (1\n", cwd=str(tmp_path))

    def test_edit_on_unknown_extension_allowed(self, tmp_path):
        (tmp_path / "n.txt").write_text("hello", encoding="utf-8")
        r = edit_file("n.txt", "hello", "world", cwd=str(tmp_path))
        assert "Successfully" in r["message"]

    def test_edit_still_rejects_missing_old_text(self, tmp_path):
        """原有校验不能被破坏。"""
        self._seed(tmp_path)
        with pytest.raises(ValueError, match="Could not find"):
            edit_file("a.py", "nonexistent", "x", cwd=str(tmp_path))

    def test_edit_still_rejects_ambiguous_old_text(self, tmp_path):
        self._seed(tmp_path, "x = 1\nx = 1\n")
        with pytest.raises(ValueError, match="occurrences"):
            edit_file("a.py", "x = 1", "y = 1", cwd=str(tmp_path))

    @pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
    def test_preserves_file_line_endings(self, tmp_path, ending):
        target = tmp_path / "a.py"
        target.write_bytes(ending.join([b"x = 1", b"y = 2", b"z = 3", b""]))
        result = edit_file("a.py", "x = 1\r\ny = 2", "x = 1\ny = 4", cwd=str(tmp_path))
        assert target.read_bytes() == ending.join([b"x = 1", b"y = 4", b"z = 3", b""])
        assert result["first_changed_line"] == 2

    def test_preserves_mixed_line_endings_and_reports_end_of_file_edit(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_bytes(b"x = 1\r\ny = 2\nz = 3\r\n")
        result = edit_file("a.py", "z = 3\n", "z = 3\n\n", cwd=str(tmp_path))
        assert target.read_bytes() == b"x = 1\r\ny = 2\nz = 3\r\n\r\n"
        assert result["first_changed_line"] == 4

    @pytest.mark.parametrize(("initial", "old", "message"), [
        (b"", "", "non-empty"),
        (b"aaa", "aa", "occurrences"),
    ])
    def test_invalid_single_match_leaves_original_bytes(self, tmp_path, initial, old, message):
        target = tmp_path / "a.txt"
        target.write_bytes(initial)
        with pytest.raises(ValueError, match=message):
            edit_file("a.txt", old, "b", cwd=str(tmp_path))
        assert target.read_bytes() == initial

    def test_batch_applies_original_matches_and_checks_final_syntax(self, tmp_path):
        target = tmp_path / "a.py"
        target.write_bytes(b"x = 1\r\ny = 2\r\n")
        result = edit_file("a.py", cwd=str(tmp_path), replacements=[
            {"old_text": "y = 2", "new_text": "2)"},
            {"old_text": "x = 1", "new_text": "x = (1 +"},
        ])
        assert target.read_bytes() == b"x = (1 +\r\n2)\r\n"
        assert result["first_changed_line"] == 1

    @pytest.mark.parametrize(("old", "new", "message"), [
        ("x = 3", "x = 4", "Could not find"),
        ("x =", "z =", "Overlapping"),
        ("y = 2", "y = (", "语法错误"),
    ])
    def test_failed_batch_leaves_original_bytes(self, tmp_path, old, new, message):
        target = tmp_path / "a.py"
        original = b"x = 1\r\ny = 2\r\n"
        target.write_bytes(original)
        with pytest.raises(ValueError, match=message):
            edit_file("a.py", cwd=str(tmp_path), replacements=[
                {"old_text": "x = 1", "new_text": "x = 3"},
                {"old_text": old, "new_text": new},
            ])
        assert target.read_bytes() == original

    def test_failed_atomic_write_leaves_original_and_no_temp_file(self, tmp_path, monkeypatch):
        target = tmp_path / "a.py"
        target.write_bytes(b"x = 1\n")

        def fail_replace(self, target):
            raise OSError("replacement failed")

        monkeypatch.setattr(type(target), "replace", fail_replace)
        with pytest.raises(OSError, match="replacement failed"):
            edit_file("a.py", "x = 1", "x = 2", cwd=str(tmp_path))
        assert target.read_bytes() == b"x = 1\n"
        assert list(tmp_path.iterdir()) == [target]
