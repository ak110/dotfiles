import os
import pathlib

import pytest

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


@pytest.mark.parametrize("contents", [("one", "two"), ("one", "three")])
@pytest.mark.parametrize("hash_only", [True, False])
def test_different_contents_are_kept_and_reported(tmp_path: pathlib.Path, contents: tuple[str, str], hash_only: bool) -> None:
    files = [tmp_path / directory / _NAME for directory in ("a", "b")]
    for file, content in zip(files, contents, strict=True):
        file.parent.mkdir()
        file.write_text(content, encoding="utf-8")

    assert delete_homonym.delete_homonym([tmp_path], pattern="*.jpg", recursive=True, hash_only=hash_only) == 1
    assert [file.read_text(encoding="utf-8") for file in files] == list(contents)
