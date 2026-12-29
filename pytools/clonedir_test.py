import errno
import os
import pathlib
import shutil
import sys

import pytest

from pytools import clonedir
from pytools._internal import file_ops


@pytest.mark.parametrize("mirror", [False, True])
def test_only_mirror_deletes_items_missing_from_source(tmp_path: pathlib.Path, mirror: bool) -> None:
    source, destination = tmp_path / "source", tmp_path / "destination"
    source.mkdir()
    (source / "new").touch()
    (destination / "only").mkdir(parents=True)
    (destination / "only/file").touch()
    (destination / "file").touch()

    clonedir.clone(source, destination, mirror=mirror)

    assert (destination / "new").is_file()
    assert (destination / "file").exists() is not mirror
    assert (destination / "only/file").exists() is not mirror


def test_mirror_into_ancestor_is_rejected_without_changes(tmp_path: pathlib.Path) -> None:
    (tmp_path / "root/source").mkdir(parents=True)
    (tmp_path / "root/source/file").touch()
    (tmp_path / "root/other").touch()

    with pytest.raises(ValueError, match="転送元が転送先の中"):
        clonedir.clone(tmp_path / "root/source", tmp_path / "root", mirror=True)

    assert {path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*")} == {
        "root",
        "root/source",
        "root/source/file",
        "root/other",
    }


@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("excludes", [None, ["backup"]])
def test_destination_inside_source_is_not_copied_into_itself(
    tmp_path: pathlib.Path, mirror: bool, excludes: list[str] | None
) -> None:
    docs = _write(tmp_path / "docs", {"sub/file": "内容"})
    backup = docs / "backup"
    for _ in range(2):
        assert clonedir.clone(docs, backup, excludes=excludes, mirror=mirror) == 0
        assert _tree(docs) == {"sub/file": "内容", "backup/sub/file": "内容"}
        assert not (backup / "backup").exists()


@pytest.mark.parametrize(("mirror", "top_only"), [(False, False), (False, True), (True, True)])
def test_ancestor_destination_is_allowed_when_source_survives(tmp_path: pathlib.Path, mirror: bool, top_only: bool) -> None:
    (tmp_path / "source").mkdir()
    (tmp_path / "source/file").touch()

    clonedir.clone(tmp_path / "source", tmp_path, mirror=mirror, top_only=top_only)

    assert (tmp_path / "source/file").is_file()
    assert (tmp_path / "file").is_file()


def _tree(root: pathlib.Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8") for path in root.rglob("*") if path.is_file()}


def _write(root: pathlib.Path, files: dict[str, str]) -> pathlib.Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _run(monkeypatch: pytest.MonkeyPatch, *args: object) -> int | str | None:
    monkeypatch.setattr(sys, "argv", ["clonedir", *map(str, args)])
    with pytest.raises(SystemExit) as exit_info:
        clonedir.main()
    return exit_info.value.code


def _deny_listing(monkeypatch: pytest.MonkeyPatch, denied: pathlib.Path) -> None:
    scandir = os.scandir

    def denying(path: pathlib.Path) -> object:
        if pathlib.Path(path) == denied:
            raise PermissionError(errno.EACCES, "denied", str(path))
        return scandir(path)

    monkeypatch.setattr(file_ops.os, "scandir", denying)


def test_mirror_deletes_nothing_when_source_is_unreadable(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source = _write(tmp_path / "source", {"dir/file": "1", "new": "2"})
    destination = _write(tmp_path / "destination", {"dir/file": "1", "old": "3"})
    _deny_listing(monkeypatch, source / "dir")

    assert _run(monkeypatch, "--mirror", source, destination) == 1

    assert _tree(destination) == {"dir/file": "1", "old": "3", "new": "2"}
    assert str(source / "dir") in caplog.text and "削除を行いません" in caplog.text


def test_unreadable_excluded_directory_does_not_stop_mirror(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _write(tmp_path / "source", {"private/file": "1", "new": "2"})
    destination = _write(tmp_path / "destination", {"private/file": "1", "old": "3"})
    _deny_listing(monkeypatch, source / "private")

    assert clonedir.clone(source, destination, excludes=["private"], mirror=True) == 0

    assert _tree(destination) == {"private/file": "1", "new": "2"}


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_mirror_keeps_excluded_files_under_missing_directories(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    source = _write(tmp_path / "source", {"file": "1"})
    destination = _write(tmp_path / "destination", {"only/a/x.log": "1", "only/a/y": "2", "only/b/z": "3"})
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("*.log\n", encoding=encoding)

    assert _run(monkeypatch, "--mirror", "--exclude", excludes, source, destination) == 0

    assert _tree(destination) == {"file": "1", "only/a/x.log": "1"}
    assert not (destination / "only/b").exists()


def test_interrupted_copy_is_repeated(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _write(tmp_path / "source", {"file": "0123456789"})
    destination = tmp_path / "destination"

    def interrupted(_source: pathlib.Path, target: pathlib.Path) -> None:
        target.write_text("0", encoding="utf-8")
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(file_ops.shutil, "copy2", interrupted)
        clonedir.clone(source, destination)
    assert not list(destination.iterdir())

    assert clonedir.clone(source, destination) == 0
    assert _tree(destination) == {"file": "0123456789"}
    assert (destination / "file").stat().st_mtime == (source / "file").stat().st_mtime


def test_failed_copy_does_not_stop_the_rest(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _write(tmp_path / "source", {"a": "1", "b": "2", "c": "3"})
    copy = shutil.copy2

    def failing(path: pathlib.Path, target: pathlib.Path) -> object:
        if path.name == "b":
            raise PermissionError(errno.EACCES, "denied", str(path))
        return copy(path, target)

    monkeypatch.setattr(file_ops.shutil, "copy2", failing)

    assert clonedir.clone(source, tmp_path / "destination") == 1
    assert _tree(tmp_path / "destination") == {"a": "1", "c": "3"}


@pytest.mark.parametrize("mirror", [False, True])
def test_kind_conflicts_are_kept_and_reported(tmp_path: pathlib.Path, mirror: bool) -> None:
    source = _write(tmp_path / "source", {"a": "file", "b/x": "directory"})
    destination = _write(tmp_path / "destination", {"a/y": "directory", "b": "file"})

    assert clonedir.clone(source, destination, mirror=mirror) == 2
    assert _tree(destination) == {"a/y": "directory", "b": "file"}


@pytest.mark.skipif(sys.platform == "win32", reason="シンボリックリンクの作成に権限が要る")
def test_copy_updates_the_file_a_link_points_to(tmp_path: pathlib.Path) -> None:
    source = _write(tmp_path / "source", {"file": "new"})
    destination = _write(tmp_path / "destination", {})
    destination.mkdir()
    outside = _write(tmp_path / "outside", {"file": "old"}) / "file"
    os.utime(outside, (1, 1))
    (destination / "file").symlink_to(outside)

    assert clonedir.clone(source, destination, mirror=True) == 0
    assert (destination / "file").is_symlink()
    assert outside.read_text(encoding="utf-8") == "new"


@pytest.mark.parametrize("mirror", [False, True])
def test_excludes_ignore_names_of_parent_directories(tmp_path: pathlib.Path, mirror: bool) -> None:
    source = _write(tmp_path / "build/source", {"keep": "1", "build/skip": "2"})
    destination = _write(tmp_path / "build/destination", {"old": "3", "build/old": "4"})

    assert clonedir.clone(source, destination, excludes=["build"], mirror=mirror) == 0

    assert _tree(destination) == {"keep": "1", "build/old": "4"} | ({} if mirror else {"old": "3"})


@pytest.mark.parametrize("pattern", ["*/skip/*", "/skip/", "skip/*", "{source}/skip"])
def test_excludes_match_top_level_entries(tmp_path: pathlib.Path, pattern: str) -> None:
    source = _write(tmp_path / "source", {"keep": "1", "skip/file": "2"})

    pattern = pattern.format(source=source.resolve().as_posix())
    assert clonedir.clone(source, tmp_path / "destination", excludes=[pattern]) == 0

    assert _tree(tmp_path / "destination") == {"keep": "1"}


def test_mirror_keeps_entries_excluded_by_absolute_destination_path(tmp_path: pathlib.Path) -> None:
    source = _write(tmp_path / "source", {"file": "1"})
    destination = _write(tmp_path / "destination", {"keep/file": "2", "old": "3"})

    excludes = [f"{destination.resolve().as_posix()}/keep"]
    assert clonedir.clone(source, destination, excludes=excludes, mirror=True) == 0

    assert _tree(destination) == {"file": "1", "keep/file": "2"}


@pytest.mark.windows
@pytest.mark.parametrize("pattern", ["log", "log/", "/log", "{source}/log", "log*/a.txt"])
def test_excludes_do_not_match_part_of_a_name(tmp_path: pathlib.Path, pattern: str) -> None:
    kept = {"catalog/item.jpg": "1", "logs.txt": "2", "sub/xlog/a.txt": "3"}
    source = _write(tmp_path / "source", {**kept, "log/a.txt": "4"})

    pattern = pattern.format(source=source.resolve().as_posix())
    assert clonedir.clone(source, tmp_path / "destination", excludes=[pattern]) == 0

    assert _tree(tmp_path / "destination") == kept


def test_excludes_match_names_at_any_depth_but_absolute_paths_only_there(tmp_path: pathlib.Path) -> None:
    source = _write(tmp_path / "source", {"a/log/x": "1", "a/b[1]/x": "2", "a/tmp/x": "3", "tmp/x": "4"})

    excludes = ["log", "a/b[1]", f"{source.resolve().as_posix()}/tmp"]
    assert clonedir.clone(source, tmp_path / "destination", excludes=excludes) == 0

    assert _tree(tmp_path / "destination") == {"a/tmp/x": "3"}


@pytest.mark.windows
@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize(
    ("source_ns", "target_ns", "content", "copied"),
    [
        (1_700_000_001_987_654_300, 1_700_000_000_000_000_000, "old", False),
        (1_700_000_001_987_654_300, 1_700_000_001_980_000_000, "old", False),
        (1_700_000_001_987_654_300, 1_700_000_000_000_000_000, "longer", True),
        (1_700_000_001_987_654_300, 1_700_000_001_123_456_700, "old", True),
        (1_700_000_002_000_000_000, 1_700_000_000_000_000_000, "old", True),
    ],
    ids=["fat", "exfat", "size", "precise", "beyond-unit"],
)
def test_coarse_destination_timestamp_is_not_an_update(
    tmp_path: pathlib.Path, mirror: bool, source_ns: int, target_ns: int, content: str, copied: bool
) -> None:
    source = _write(tmp_path / "source", {"file": "new"})
    destination = _write(tmp_path / "destination", {"file": content})
    os.utime(source / "file", ns=(source_ns, source_ns))
    os.utime(destination / "file", ns=(target_ns, target_ns))

    assert clonedir.clone(source, destination, mirror=mirror) == 0

    assert _tree(destination) == {"file": "new" if copied else content}
