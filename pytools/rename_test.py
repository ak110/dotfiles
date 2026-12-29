import pathlib
import re
import subprocess
import sys
import typing

import pytest

from pytools import rename


class TestRename:
    def _run(self, *args: str, cwd: pathlib.Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "pytools.rename", *args],
            capture_output=True,
            text=True,
            cwd=cwd,
            check=True,
        )

    def test_stem_rename(self, tmp_path):
        (tmp_path / "foo_bar.txt").touch()
        (tmp_path / "foo_baz.txt").touch()
        self._run("foo", "qux", str(tmp_path / "foo_bar.txt"), str(tmp_path / "foo_baz.txt"), cwd=tmp_path)
        assert (tmp_path / "qux_bar.txt").exists()
        assert (tmp_path / "qux_baz.txt").exists()

    def test_name_rename(self, tmp_path):
        (tmp_path / "hello.txt").touch()
        self._run("--name", r"\.txt$", ".md", str(tmp_path / "hello.txt"), cwd=tmp_path)
        assert (tmp_path / "hello.md").exists()
        assert not (tmp_path / "hello.txt").exists()

    def test_fullpath_rename(self, tmp_path: pathlib.Path) -> None:
        source_dir = tmp_path / "fullpath_source"
        source_dir.mkdir()
        (tmp_path / "fullpath_destination").mkdir()
        source = source_dir / "item.txt"
        source.touch()

        self._run("--fullpath", "fullpath_source", "fullpath_destination", str(source), cwd=tmp_path)

        assert (tmp_path / "fullpath_destination" / "item.txt").exists()
        assert not source.exists()

    def test_dry_run(self, tmp_path):
        (tmp_path / "original.txt").touch()
        self._run("--dry-run", "original", "renamed", str(tmp_path / "original.txt"), cwd=tmp_path)
        assert (tmp_path / "original.txt").exists()
        assert not (tmp_path / "renamed.txt").exists()

    def test_ignore_case(self, tmp_path):
        (tmp_path / "FOO.txt").touch()
        self._run("--ignore-case", "foo", "bar", str(tmp_path / "FOO.txt"), cwd=tmp_path)
        assert (tmp_path / "bar.txt").exists()


class TestPatternFile:
    def test_rename_tree_with_pattern_file(self, tmp_path: pathlib.Path) -> None:

        (tmp_path / "img_01.txt").touch()
        (tmp_path / "img_02.txt").touch()
        pf = tmp_path / "rules.txt"

        pf.write_text("# 先頭のコメント行\n^img_\t\n", encoding="utf-8")
        rules = rename.load_pattern_file(pf)
        assert len(rules) == 1
        rename.rename_tree(tmp_path, rules)
        assert (tmp_path / "01.txt").exists()
        assert (tmp_path / "02.txt").exists()

    def test_rename_tree_files_only(self, tmp_path: pathlib.Path) -> None:

        sub = tmp_path / "sub_dir"
        sub.mkdir()
        (tmp_path / "sub_file.txt").touch()
        pf = tmp_path / "rules.txt"
        pf.write_text("^sub_\t\n", encoding="utf-8")
        rules = rename.load_pattern_file(pf)
        rename.rename_tree(tmp_path, rules, files_only=True)
        assert (tmp_path / "file.txt").exists()
        assert sub.exists()

    def test_dollar_capture_reference(self, tmp_path: pathlib.Path) -> None:

        (tmp_path / "img_001.txt").touch()
        pf = tmp_path / "rules.txt"
        pf.write_text(r"^img_(\d+)" + "\t" + r"page_$1" + "\n", encoding="utf-8")
        rules = rename.load_pattern_file(pf)
        rename.rename_tree(tmp_path, rules)
        assert (tmp_path / "page_001.txt").exists()

    def test_dollar_dollar_literal_and_double_digit(self, tmp_path: pathlib.Path) -> None:

        pattern = "^" + "".join(r"(\d)" for _ in range(10)) + r"\.txt$"
        replacement = r"$$_$10$1.txt"
        (tmp_path / "0123456789.txt").touch()
        pf = tmp_path / "rules.txt"
        pf.write_text(pattern + "\t" + replacement + "\n", encoding="utf-8")
        rules = rename.load_pattern_file(pf)
        rename.rename_tree(tmp_path, rules)
        assert (tmp_path / "$_90.txt").exists()

    def test_backslash_in_replacement_is_literal(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / "abc.txt").touch()
        pf = tmp_path / "rules.txt"

        pf.write_text(r"^(a)" + "\t" + r"\1z" + "\n", encoding="utf-8")
        rules = rename.load_pattern_file(pf)
        rename.rename_tree(tmp_path, rules)
        assert (tmp_path / r"\1zbc.txt").exists()

    def test_rename_tree_dirs_only(self, tmp_path: pathlib.Path) -> None:

        sub = tmp_path / "sub_dir"
        sub.mkdir()
        (tmp_path / "sub_file.txt").touch()
        pf = tmp_path / "rules.txt"
        pf.write_text("^sub_\t\n", encoding="utf-8")
        rules = rename.load_pattern_file(pf)
        rename.rename_tree(tmp_path, rules, dirs_only=True)
        assert (tmp_path / "dir").exists()
        assert (tmp_path / "sub_file.txt").exists()


class TestCollisionAndScope:
    @staticmethod
    def _run_main(monkeypatch: pytest.MonkeyPatch, *args: str) -> int | str | None:
        monkeypatch.setattr(sys, "argv", ["py-rename", *args])
        with pytest.raises(SystemExit) as exc_info:
            rename.main()
        return exc_info.value.code

    @pytest.mark.parametrize("overwrite", [False, True])
    def test_args_form_overwrites_only_on_request(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, overwrite: bool
    ) -> None:
        for number in ("1", "2"):
            (tmp_path / f"img{number}.txt").write_text(number, encoding="utf-8")
        options = ["--overwrite"] if overwrite else []

        code = self._run_main(monkeypatch, *options, r"\d", "", str(tmp_path / "img1.txt"), str(tmp_path / "img2.txt"))

        assert code == (0 if overwrite else 1)
        assert (tmp_path / "img.txt").read_text(encoding="utf-8") == ("2" if overwrite else "1")
        assert (tmp_path / "img2.txt").exists() is not overwrite

    def test_case_only_rename_is_not_a_collision(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        source = tmp_path / "foo.txt"
        source.write_bytes(b"original")

        assert self._run_main(monkeypatch, "foo", "Foo", str(source)) == 0
        assert [path.name for path in tmp_path.iterdir()] == ["Foo.txt"]
        assert (tmp_path / "Foo.txt").read_bytes() == b"original"

    @pytest.mark.parametrize("pattern_file", [False, True])
    def test_case_only_rename_protects_link_target(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, pattern_file: bool
    ) -> None:
        source, target = tmp_path / "foo.txt", tmp_path / "Foo.txt"
        target.write_bytes(b"original")
        if source.exists():
            pytest.skip("大小文字の異なる2項目を作れない")
        source.symlink_to(target.name)
        args = ["foo", "Foo", str(source)]
        if pattern_file:
            rules = tmp_path / "rules"
            rules.write_text("foo\tFoo\n", encoding="utf-8")
            args = ["-f", str(rules), "-t", str(tmp_path)]

        assert self._run_main(monkeypatch, *args) == 1
        assert source.readlink() == pathlib.Path(target.name)
        assert not target.is_symlink()
        assert target.read_bytes() == b"original"

    def test_recursive_rename_covers_items_under_renamed_directory(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / "foo1/foo2").mkdir(parents=True)
        (tmp_path / "foo1/foo2/foo3.txt").touch()
        rules = [rename.RenameRule(pattern=re.compile("foo"), replacement="bar")]

        assert rename.rename_tree(tmp_path, rules, recursive=True) == 0
        assert (tmp_path / "bar1/bar2/bar3.txt").is_file()

    def test_args_form_uses_target_dir_and_filters(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        current, target = tmp_path / "current", tmp_path / "target"
        current.mkdir()
        (current / "foo.txt").touch()
        (target / "foo_dir").mkdir(parents=True)
        (target / "foo_dir/foo.txt").touch()
        monkeypatch.chdir(current)

        assert self._run_main(monkeypatch, "-r", "-F", "-t", str(target), "foo", "bar") == 0
        assert (current / "foo.txt").is_file()
        assert (target / "foo_dir/bar.txt").is_file()

    @pytest.mark.parametrize(
        "pattern,replacement,expected",
        [("a1", "[$0]", "[a1].txt"), ("(a)()()()()()()()()()1", "$100", "0.txt")],
    )
    def test_dollar_reference_is_not_read_as_octal(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, pattern: str, replacement: str, expected: str
    ) -> None:
        (tmp_path / "a1.txt").touch()
        rules = tmp_path / "rules"
        rules.write_text(f"{pattern}\t{replacement}\n", encoding="utf-8")

        assert self._run_main(monkeypatch, "-f", str(rules), "-F", "-t", str(tmp_path)) == 0
        assert (tmp_path / expected).is_file()


class TestExitCode:
    @staticmethod
    def _run_main(monkeypatch: pytest.MonkeyPatch, *args: str) -> int | str | None:
        monkeypatch.setattr(sys, "argv", ["py-rename", *args])
        with pytest.raises(SystemExit) as exc_info:
            rename.main()
        return exc_info.value.code

    @staticmethod
    def _fail_rename_of(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        real_rename = pathlib.Path.rename

        def flaky_rename(self: pathlib.Path, target: typing.Any, *args: typing.Any, **kwargs: typing.Any) -> pathlib.Path:
            if self.name == name:
                raise PermissionError("denied")
            return real_rename(self, target, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "rename", flaky_rename)

    def test_args_form_exit_code_one_on_failure(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "foo_a.txt").touch()
        (tmp_path / "foo_b.txt").touch()
        self._fail_rename_of(monkeypatch, "foo_a.txt")

        code = self._run_main(monkeypatch, "foo", "bar", str(tmp_path / "foo_a.txt"), str(tmp_path / "foo_b.txt"))

        assert code == 1
        assert (tmp_path / "foo_a.txt").exists()
        assert (tmp_path / "bar_b.txt").exists()

    def test_args_form_exit_code_zero_without_failure(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "foo_a.txt").touch()

        assert self._run_main(monkeypatch, "foo", "bar", str(tmp_path / "foo_a.txt")) == 0
        assert (tmp_path / "bar_a.txt").exists()

    @pytest.mark.parametrize("mode", ["--name", "--stem", "--fullpath"])
    def test_args_form_keeps_items_whose_new_name_is_empty(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: str
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "abc").touch()
        (tmp_path / "foo_b.txt").touch()

        assert self._run_main(monkeypatch, "--overwrite", mode, "^abc$|foo", "", "abc", "foo_b.txt") == 1

        assert {path.name for path in tmp_path.iterdir()} == {"abc", "_b.txt"}
        assert "置換後の名前が空になる" in caplog.text

    @pytest.mark.parametrize("replacement", ["", "sub/"])
    def test_stem_form_does_not_leave_only_the_suffix(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, replacement: str
    ) -> None:
        (tmp_path / "a.txt").touch()

        assert self._run_main(monkeypatch, "-P", "--stem", "^a$", replacement, str(tmp_path / "a.txt")) == 1

        assert [path.name for path in tmp_path.iterdir()] == ["a.txt"]
        assert "置換後の名前が空になる" in caplog.text

    def test_stem_form_moves_into_new_directory(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "a.txt").touch()

        assert self._run_main(monkeypatch, "-P", "--stem", "^a$", "sub/b", str(tmp_path / "a.txt")) == 0

        assert (tmp_path / "sub/b.txt").is_file()

    @pytest.mark.parametrize("line", ["foo bar", "X\tfoo\tbar", "F\tfoo\tbar\tbaz"])
    def test_malformed_pattern_file_renames_nothing(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], line: str
    ) -> None:
        target = tmp_path / "target"
        target.mkdir()
        (target / "foo.txt").touch()
        rules = tmp_path / "rules.txt"
        rules.write_text(f"foo\tbar\n{line}\n", encoding="utf-8")

        assert self._run_main(monkeypatch, "-f", str(rules), "-t", str(target)) == 2

        assert [path.name for path in target.iterdir()] == ["foo.txt"]
        assert f"{rules}:2: " in capsys.readouterr().err

    def test_fullpath_keeps_item_whose_last_part_becomes_empty(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        source = tmp_path / "dir" / "abc"
        source.parent.mkdir()
        source.touch()

        assert self._run_main(monkeypatch, "--fullpath", "abc$", "", str(source)) == 1

        assert source.is_file()
        assert "置換後の名前が空になる" in caplog.text and "同名の項目" not in caplog.text

    def test_pattern_file_form_exit_code_one_on_failure(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        target = tmp_path / "target"
        target.mkdir()
        (target / "foo_a.txt").touch()
        (target / "foo_b.txt").touch()
        pf = tmp_path / "rules.txt"
        pf.write_text("^foo_\tbar_\n", encoding="utf-8")
        self._fail_rename_of(monkeypatch, "foo_a.txt")

        assert self._run_main(monkeypatch, "-f", str(pf), "-t", str(target)) == 1
        assert (target / "foo_a.txt").exists()
        assert (target / "bar_b.txt").exists()

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
    def test_pattern_file_form_exit_code_zero_without_failure(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, encoding: str
    ) -> None:
        target = tmp_path / "target"
        target.mkdir()
        (target / "foo_a.txt").touch()
        pf = tmp_path / "rules.txt"
        pf.write_text("^foo_\tbar_\n", encoding=encoding)

        assert self._run_main(monkeypatch, "-f", str(pf), "-t", str(target)) == 0
        assert (target / "bar_a.txt").exists()

    def test_pattern_file_form_exit_code_one_on_collision(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "target"
        target.mkdir()
        for number in ("1", "2"):
            (target / f"img{number}.txt").write_text(number, encoding="utf-8")
        pf = tmp_path / "rules.txt"
        pf.write_text("\\d\t\n", encoding="utf-8")

        assert self._run_main(monkeypatch, "-f", str(pf), "-t", str(target)) == 1
        assert sorted(path.read_text(encoding="utf-8") for path in target.iterdir()) == ["1", "2"]


def test_pattern_file_applies_an_additional_rule_that_removes_text(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "foo_bar.txt").touch()
    rules = tmp_path / "rules.tsv"
    rules.write_text("bar\tbaz\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["py-rename", "-f", str(rules), "-t", str(target), "foo_", ""])
    with pytest.raises(SystemExit) as exc_info:
        rename.main()
    assert exc_info.value.code == 0
    assert [path.name for path in target.iterdir()] == ["baz.txt"]
