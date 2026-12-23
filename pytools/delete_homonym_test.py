import os
import pathlib

from pytools import delete_homonym

_NAME = "a" * 32 + ".jpg"


def test_overlapping_paths_keep_the_only_copy(tmp_path: pathlib.Path) -> None:
    only = tmp_path / "sub" / _NAME
    only.parent.mkdir()
    only.touch()

    delete_homonym.delete_homonym([tmp_path, only.parent, tmp_path], pattern="*.jpg", recursive=True)

    assert only.is_file()


def test_newer_duplicate_is_deleted(tmp_path: pathlib.Path) -> None:
    older, newer = tmp_path / "older" / _NAME, tmp_path / "newer" / _NAME
    for timestamp, file in ((2_000, newer), (1_000, older)):
        file.parent.mkdir()
        file.touch()
        os.utime(file, (timestamp, timestamp))

    delete_homonym.delete_homonym([newer.parent, older.parent], pattern="*.jpg")

    assert older.is_file()
    assert not newer.exists()
