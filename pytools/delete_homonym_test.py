import os
import pathlib
import sys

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


@pytest.mark.parametrize(
    ("pattern", "recursive", "subdirs"),
    [
        ("*/*.jpg", False, ("A", "B")),
        ("**/*.jpg", False, ("A", "B")),
        ("*.jpg", True, ("A", "B")),
        ("**/*.jpg", False, ("A/one", "A/two", "B/one", "B/two")),
        ("*/*.jpg", True, ("A/one", "A/two", "B/one", "B/two")),
    ],
)
def test_same_timestamp_keeps_first_glob_match(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, pattern: str, recursive: bool, subdirs: tuple[str, ...]
) -> None:
    for subdir in subdirs:
        file = tmp_path / subdir / "same.jpg"
        file.parent.mkdir(parents=True)
        file.write_bytes(b"same")
        os.utime(file, (1_000, 1_000))
    expected = next(tmp_path.rglob(pattern) if recursive else tmp_path.glob(pattern))
    options = ["-r"] if recursive else []
    monkeypatch.setattr(sys, "argv", ["deletehomonym", "-n", *options, pattern, str(tmp_path)])
    with pytest.raises(SystemExit) as result:
        delete_homonym.main()
    assert result.value.code == 0
    assert list(tmp_path.rglob("same.jpg")) == [expected]


@pytest.mark.parametrize("contents", [("one", "two"), ("one", "three")])
@pytest.mark.parametrize("hash_only", [True, False])
def test_different_contents_are_kept_and_reported(tmp_path: pathlib.Path, contents: tuple[str, str], hash_only: bool) -> None:
    files = [tmp_path / directory / _NAME for directory in ("a", "b")]
    for file, content in zip(files, contents, strict=True):
        file.parent.mkdir()
        file.write_text(content, encoding="utf-8")

    assert delete_homonym.delete_homonym([tmp_path], pattern="*.jpg", recursive=True, hash_only=hash_only) == 1
    assert [file.read_text(encoding="utf-8") for file in files] == list(contents)


@pytest.mark.parametrize("dry_run", [False, True])
def test_only_real_deletion_is_logged(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool) -> None:
    files = [tmp_path / directory / _NAME for directory in ("a", "b")]
    for file in files:
        file.parent.mkdir()
        file.touch()
        os.utime(file, (1_000, 1_000))
    log = tmp_path / "deleted.log"
    options = ["--dry-run"] if dry_run else []
    monkeypatch.setattr(sys, "argv", ["delete-homonym", "-f", str(log), *options, "*.jpg", *(str(f.parent) for f in files)])

    with pytest.raises(SystemExit) as exit_info:
        delete_homonym.main()

    assert exit_info.value.code == 0
    assert log.exists() is not dry_run
    assert files[1].exists() is dry_run
