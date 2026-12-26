import pathlib
import sys

import pytest

from pytools import mvdir


def _run(monkeypatch: pytest.MonkeyPatch, *args: pathlib.Path) -> int | str | None:
    monkeypatch.setattr(sys, "argv", ["mvdir", *map(str, args)])
    with pytest.raises(SystemExit) as exit_info:
        mvdir.main()
    return exit_info.value.code


def test_merges_into_existing_directory(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, destination = tmp_path / "移動 元", tmp_path / "移動 先"
    (source / "sub").mkdir(parents=True)
    (destination / "sub").mkdir(parents=True)
    (source / "sub/new").write_text("new", encoding="utf-8")
    (destination / "sub/old").write_text("old", encoding="utf-8")

    assert _run(monkeypatch, source, destination) == 0

    assert not source.exists()
    assert {path.name for path in (destination / "sub").iterdir()} == {"new", "old"}


def test_same_name_keeps_both_files_and_fails(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, destination = tmp_path / "source", tmp_path / "destination"
    for directory in (source, destination):
        (directory / "sub").mkdir(parents=True)
        (directory / "sub/same").write_text(directory.name, encoding="utf-8")
    (source / "other").write_text("other", encoding="utf-8")

    assert _run(monkeypatch, source, destination) == 1

    assert (source / "sub/same").read_text(encoding="utf-8") == "source"
    assert (destination / "sub/same").read_text(encoding="utf-8") == "destination"
    assert (destination / "other").is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="シンボリックリンクの作成に権限が要る")
def test_directory_link_is_moved_without_touching_its_target(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").touch()
    source, destination = tmp_path / "source", tmp_path / "destination"
    source.mkdir()
    (source / "link").symlink_to(outside)

    assert _run(monkeypatch, source, destination) == 0

    assert (outside / "keep").is_file()
    assert (destination / "link").readlink() == outside


@pytest.mark.parametrize("nested", [".", "inner"])
def test_destination_inside_source_is_rejected(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, nested: str) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "keep").touch()

    assert _run(monkeypatch, source, source / nested) == 2

    assert [path.name for path in source.iterdir()] == ["keep"]


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_source_that_is_not_a_directory_leaves_no_destination(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    source, destination = tmp_path / "source", tmp_path / "new" / "destination"
    if kind == "file":
        source.write_text("keep", encoding="utf-8")

    assert _run(monkeypatch, source, destination) == 1

    assert [path.name for path in tmp_path.iterdir()] == (["source"] if kind == "file" else [])
