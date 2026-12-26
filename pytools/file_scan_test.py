import errno
import os
import sys
from collections.abc import Callable
from pathlib import Path

import PIL.Image
import pytest

from pytools import check_image_sizes, delete_homonym, ecoutilities, imageconverter, rename2hash, repack_archive, rmdirs


@pytest.fixture(name="album")
def _album(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    album = tmp_path / "album"
    (album / "locked").mkdir(parents=True)
    (album / "locked" / "secret.txt").write_bytes(b"secret")
    with PIL.Image.new("RGB", (4, 4)) as image:
        image.save(album / "photo.png")
    scandir = os.scandir

    def deny_locked(path: Path | str | int) -> object:
        if not isinstance(path, int) and Path(path) in {album / "locked", tmp_path / "bk/album/locked"}:
            raise PermissionError(errno.EACCES, "denied", str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", deny_locked)
    return album


@pytest.mark.parametrize(
    ("main", "args"),
    [
        (rename2hash.main, ["rename2hash", "-r"]),
        (delete_homonym.main, ["deletehomonym", "-r", "*.png"]),
        (ecoutilities.main, ["EcoUtilities", "DeleteEmptyFolders"]),
        (rmdirs.main, ["rmdirs", "^cache$"]),
        (imageconverter.main, ["py-imageconverter"]),
        (repack_archive.main, ["repack-archive"]),
        (check_image_sizes.main, ["check-image-sizes"]),
    ],
)
def test_unreadable_subdirectory(
    album: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    main: Callable[[], None],
    args: list[str],
) -> None:
    trashed: list[str] = []
    monkeypatch.setattr(repack_archive.send2trash, "send2trash", trashed.append)
    monkeypatch.setattr(sys, "argv", [*args, str(album)])
    with pytest.raises(SystemExit) as result:
        main()
    assert result.value.code == 1
    assert "locked" in caplog.text
    assert not trashed
    if main is repack_archive.main:
        album = album.parent / "bk" / album.name
    if main is imageconverter.main:
        assert (album / "photo.jpg").is_file()
    assert (album / "locked" / "secret.txt").read_bytes() == b"secret"


@pytest.mark.parametrize(
    ("main", "args"),
    [
        (rename2hash.main, ["rename2hash"]),
        (check_image_sizes.main, ["check-image-sizes"]),
        (delete_homonym.main, ["deletehomonym", "*.png"]),
        (ecoutilities.main, ["EcoUtilities", "DeleteEmptyFolders"]),
    ],
)
def test_missing_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    main: Callable[[], None],
    args: list[str],
) -> None:
    missing = tmp_path / "missing"
    monkeypatch.setattr(sys, "argv", [*args, str(missing)])
    with pytest.raises(SystemExit) as result:
        main()
    assert result.value.code == 1
    assert str(missing) in caplog.text


@pytest.mark.parametrize("mode", ["RandomList", "RandomM3U8"])
@pytest.mark.parametrize("missing", [False, True])
def test_incomplete_scan_preserves_existing_list(
    album: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: str, missing: bool
) -> None:
    source = album / "missing" if missing else album
    output = album.parent / "list"
    output.write_bytes(b"original")
    monkeypatch.setattr(sys, "argv", ["EcoUtilities", mode, str(source), str(output)])
    with pytest.raises(SystemExit) as result:
        ecoutilities.main()
    assert result.value.code == 1
    assert str(source if missing else album / "locked") in caplog.text
    assert output.read_bytes() == b"original"


@pytest.mark.parametrize(("mode", "encoding"), [("RandomList", "cp932"), ("RandomM3U8", "utf-8-sig")])
def test_complete_scan_writes_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, encoding: str) -> None:
    monkeypatch.chdir(tmp_path)
    source = Path("music/album/曲.mp3")
    source.parent.mkdir(parents=True)
    source.touch()
    monkeypatch.setattr(sys, "argv", ["EcoUtilities", mode, "music", "list"])
    with pytest.raises(SystemExit) as result:
        ecoutilities.main()
    assert result.value.code == 0
    assert Path("list").read_bytes() == str(source).encode(encoding)


@pytest.mark.parametrize("args", [["RandomList"], ["RandomM3U8", "--encoding", "cp932"]])
def test_unwritable_file_name_preserves_existing_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, args: list[str]
) -> None:
    source = tmp_path / "music"
    source.mkdir()
    (source / "🎵.mp3").touch()
    output = tmp_path / "list"
    output.write_bytes(b"original")
    monkeypatch.setattr(sys, "argv", ["EcoUtilities", *args, str(source), str(output)])
    with pytest.raises(SystemExit) as result:
        ecoutilities.main()
    assert result.value.code == 1
    assert str(output) in caplog.text
    assert output.read_bytes() == b"original"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["list", "music"]


def test_conversion_records_scan_error_alongside_success(album: Path) -> None:
    summary = imageconverter.convert_directory(album)
    assert summary.success_count == 1
    assert [(path, severity) for path, severity, _ in summary.events] == [(album / "locked", "error")]


@pytest.mark.parametrize(("pattern", "code"), [("*.png", 0), ("**/*.png", 1)])
def test_conversion_scans_only_selected_directories(
    album: Path, monkeypatch: pytest.MonkeyPatch, pattern: str, code: int
) -> None:
    (album / ".hidden.png").write_bytes((album / "photo.png").read_bytes())
    monkeypatch.setattr(sys, "argv", ["py-imageconverter", str(album / pattern)])
    with pytest.raises(SystemExit) as result:
        imageconverter.main()
    assert result.value.code == code
    assert (album / "photo.jpg").is_file()
    assert (album / ".hidden.png").is_file()


def test_rename_pattern_selects_only_matching_subtrees(album: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nested = album / "part1/pages"
    nested.mkdir(parents=True)
    (nested / ".hidden.txt").write_bytes(b"")
    monkeypatch.setattr(sys, "argv", ["rename2hash", str(album), "part[12]/**/*.txt"])
    with pytest.raises(SystemExit) as result:
        rename2hash.main()
    assert result.value.code == 0
    assert (nested / "d41d8cd98f00b204e9800998ecf8427e.txt").is_file()
    assert (album / "photo.png").is_file()
