import hashlib
import pathlib
import sys
import typing

import pytest

from pytools import rename2hash


def _run_main(monkeypatch: pytest.MonkeyPatch, *args: str) -> int | str | None:
    monkeypatch.setattr(sys, "argv", ["rename2hash", *args])
    with pytest.raises(SystemExit) as exc_info:
        rename2hash.main()
    return exc_info.value.code


def _md5_name(content: bytes, suffix: str) -> str:
    return hashlib.md5(content, usedforsecurity=False).hexdigest() + suffix


def test_exit_code_one_when_read_fails_and_continues(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "unreadable.txt").write_bytes(b"a")
    (tmp_path / "readable.txt").write_bytes(b"b")
    real_md5 = rename2hash._md5_of_file

    def flaky_md5(path: pathlib.Path, **kwargs: typing.Any) -> str:
        del kwargs
        if path.name == "unreadable.txt":
            raise PermissionError("denied")
        return real_md5(path)

    monkeypatch.setattr(rename2hash, "_md5_of_file", flaky_md5)

    assert _run_main(monkeypatch, str(tmp_path)) == 1
    assert (tmp_path / "unreadable.txt").exists()
    assert (tmp_path / _md5_name(b"b", ".txt")).exists()


def test_exit_code_zero_without_failure(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.txt").write_bytes(b"a")

    assert _run_main(monkeypatch, str(tmp_path)) == 0
    assert (tmp_path / _md5_name(b"a", ".txt")).exists()


def test_keeps_file_edited_after_it_was_named_by_hash(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    edited = tmp_path / _md5_name(b"original", ".txt")
    edited.write_bytes(b"edited")
    (tmp_path / "copy.txt").write_bytes(b"original")
    for _ in range(2):
        _run_main(monkeypatch, str(tmp_path))
    assert sorted(path.read_bytes() for path in tmp_path.iterdir()) == [b"edited", b"original"]
    assert _run_main(monkeypatch, str(tmp_path)) == 0


def test_dry_run_leaves_the_log_untouched(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_bytes(b"a")
    log = tmp_path / "rename.log"
    assert _run_main(monkeypatch, "-d", "-f", str(log), str(source)) == 0
    assert not log.exists()
    assert (source / "a.txt").exists()


def test_directory_at_the_new_name_does_not_stop_later_files(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocked, renamed = [tmp_path / name for name in ("a.txt", "b.txt")]
    blocked.write_bytes(b"a")
    renamed.write_bytes(b"b")
    (tmp_path / _md5_name(b"a", ".txt")).mkdir()
    monkeypatch.setattr(rename2hash.file_ops, "scan_files", lambda *_args, **_kwargs: [blocked, renamed])
    assert _run_main(monkeypatch, str(tmp_path)) == 1
    assert blocked.read_bytes() == b"a"
    assert (tmp_path / _md5_name(b"b", ".txt")).read_bytes() == b"b"


@pytest.mark.parametrize("recursive", [False, True])
def test_appends_only_input_renames(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, recursive: bool) -> None:
    directory = tmp_path / "nested" if recursive else tmp_path
    directory.mkdir(exist_ok=True)
    log = directory / "changes.log"
    args = ["-r"] if recursive else []
    expected = []
    for name in ("first", "second"):
        source = directory / f"{name}.txt"
        source.write_bytes(name.encode())
        target = directory / _md5_name(name.encode(), ".txt")
        assert _run_main(monkeypatch, *args, "-f", str(log), str(tmp_path)) == 0
        assert target.read_bytes() == name.encode()
        expected.append(f"{source}\t{target}")
        assert log.read_text(encoding="utf-8").splitlines() == expected


def test_preserves_log_as_destination_even_with_same_contents(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "empty.log"
    source.touch()
    log = tmp_path / _md5_name(b"", ".log")
    assert _run_main(monkeypatch, "-f", str(log), str(tmp_path)) == 1
    assert source.read_bytes() == log.read_bytes() == b""


@pytest.mark.skipif(sys.platform == "win32", reason="Windowsのリンクの作成には権限が要る")
def test_link_to_the_hash_named_file_keeps_the_content(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / _md5_name(b"a", ".txt")
    target.write_bytes(b"a")
    link = tmp_path / "a.txt"
    link.symlink_to(target.name)

    assert _run_main(monkeypatch, str(tmp_path)) == 0

    assert link.is_symlink()
    assert target.read_bytes() == link.read_bytes() == b"a"


@pytest.mark.parametrize("hard_link", [False, True])
def test_replace_duplicate(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, hard_link: bool) -> None:
    source = tmp_path / "input.txt"
    target = tmp_path / _md5_name(b"same", ".txt")
    source.write_bytes(b"same")
    if hard_link:
        target.hardlink_to(source)
    else:
        target.write_bytes(b"same")

        def deny(_self: pathlib.Path, _target: pathlib.Path) -> typing.Never:
            raise PermissionError

        monkeypatch.setattr(pathlib.Path, "replace", deny)
        monkeypatch.setattr(pathlib.Path, "rename", deny)

    assert _run_main(monkeypatch, str(tmp_path)) == (0 if hard_link else 1)
    assert target.read_bytes() == b"same"
    assert source.read_bytes() == b"same"


def test_other_link_removed_after_comparison(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "copy.txt"
    target = tmp_path / _md5_name(b"same", ".txt")
    source.write_bytes(b"same")
    target.hardlink_to(source)
    samefile = pathlib.Path.samefile

    def remove_after_check(path: pathlib.Path, other: pathlib.Path) -> bool:
        equal = samefile(path, other)
        if equal and {path, other} == {source, target}:
            target.unlink()
        return equal

    monkeypatch.setattr(pathlib.Path, "samefile", remove_after_check)
    assert _run_main(monkeypatch, str(tmp_path), "copy.txt") == 0
    assert source.read_bytes() == b"same"
    assert not target.exists()
