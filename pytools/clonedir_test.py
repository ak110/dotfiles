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


@pytest.mark.parametrize("source,destination", [("root/source", "root"), ("root", "root/copy"), ("root", "root")])
def test_overlapping_directories_are_rejected_without_changes(tmp_path: pathlib.Path, source: str, destination: str) -> None:
    (tmp_path / "root/source").mkdir(parents=True)
    (tmp_path / "root/source/file").touch()
    (tmp_path / "root/other").touch()

    with pytest.raises(ValueError, match="重なっています"):
        clonedir.clone(tmp_path / source, tmp_path / destination, mirror=True)

    assert {path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*")} == {
        "root",
        "root/source",
        "root/source/file",
        "root/other",
    }
