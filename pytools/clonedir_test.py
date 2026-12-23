import pathlib

import pytest

from pytools import clonedir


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
def test_destination_inside_source_is_copied_when_excluded(tmp_path: pathlib.Path, mirror: bool) -> None:
    docs = tmp_path / "docs"
    (docs / "sub").mkdir(parents=True)
    (docs / "sub/file").write_text("内容", encoding="utf-8")
    for _ in range(2):
        clonedir.clone(docs, docs / "backup", excludes=["backup"], mirror=mirror)
        assert sorted(path.relative_to(docs).as_posix() for path in docs.rglob("*") if path.is_file()) == [
            "backup/sub/file",
            "sub/file",
        ]


@pytest.mark.parametrize(("mirror", "top_only"), [(False, False), (False, True), (True, True)])
def test_ancestor_destination_is_allowed_when_source_survives(tmp_path: pathlib.Path, mirror: bool, top_only: bool) -> None:
    (tmp_path / "source").mkdir()
    (tmp_path / "source/file").touch()

    clonedir.clone(tmp_path / "source", tmp_path, mirror=mirror, top_only=top_only)

    assert (tmp_path / "source/file").is_file()
    assert (tmp_path / "file").is_file()
