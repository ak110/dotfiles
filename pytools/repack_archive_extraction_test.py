import io
import os
import pathlib
import stat
import sys
import tarfile
import warnings
import zipfile

import pdf2image.exceptions
import PIL.Image
import pytest

from pytools import repack_archive
from pytools._internal.repack_archive_test_helpers import _run_main

type _Entries = list[tuple[str, bytes, str | None]]


def _write(path: pathlib.Path, entries: _Entries) -> None:
    if path.suffix == ".zip":
        with warnings.catch_warnings(), zipfile.ZipFile(path, "w") as zf:
            warnings.simplefilter("ignore", UserWarning)
            for name, data, link in entries:
                info = zipfile.ZipInfo(name)
                if link is not None:
                    info.create_system = 3
                    info.external_attr = ((stat.S_IFIFO if link == "fifo" else stat.S_IFLNK) | 0o777) << 16
                zf.writestr(info, data if link is None else b"a.txt")
        return
    with tarfile.open(path, "w") as tar:
        for name, data, link in entries:
            member = tarfile.TarInfo(name)
            if link is None:
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
            else:
                member.type = {"hard": tarfile.LNKTYPE, "symbolic": tarfile.SYMTYPE, "fifo": tarfile.FIFOTYPE}[link]
                member.linkname = "a.txt"
                tar.addfile(member)


def _read(path: pathlib.Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


@pytest.fixture(name="trashed")
def _trashed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    trashed: list[str] = []
    monkeypatch.setattr(repack_archive.send2trash, "send2trash", trashed.append)
    return trashed


_FIRST = ("a.txt", b"first", None)


@pytest.mark.parametrize(
    ("suffix", "second", "reason"),
    [
        (".zip", ("a.txt", b"last", None), "複数"),
        (".tar", ("a.txt", b"last", None), "複数"),
        (".zip", ("b.txt", b"", "symbolic"), "リンク"),
        (".tar", ("b.txt", b"", "symbolic"), "リンク"),
        (".tar", ("b.txt", b"", "hard"), "リンク"),
        (".zip", ("b.txt", b"", "fifo"), "通常のファイルではない"),
        (".tar", ("b.txt", b"", "fifo"), "通常のファイルではない"),
    ],
)
def test_entry_that_cannot_be_extracted_keeps_the_original(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trashed: list[str],
    suffix: str,
    second: tuple[str, bytes, str | None],
    reason: str,
) -> None:
    archive = tmp_path / f"sample{suffix}"
    _write(archive, [_FIRST, second])
    original = archive.read_bytes()

    assert _run_main(monkeypatch, [str(archive)]) == 1

    assert not trashed
    assert original in [path.read_bytes() for path in tmp_path.rglob("sample.*") if path.is_file()]
    assert _read(tmp_path / "sample.zip") == {"a.txt": b"first"}
    assert any(second[0] in message and reason in message for message in caplog.messages)


@pytest.mark.parametrize("suffix", [".zip", ".tar"])
def test_empty_and_excluded_entries_are_not_failures(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, trashed: list[str], suffix: str
) -> None:
    archive = tmp_path / f"sample{suffix}"
    _write(
        archive,
        [_FIRST, ("empty.txt", b"", None), ("skip.tmp", b"1", None), ("skip.tmp", b"2", None), ("l.tmp", b"", "symbolic")],
    )
    config = tmp_path / "config.yaml"
    config.write_text("ignore_files:\n  - '*.tmp'\n", encoding="utf-8")

    assert _run_main(monkeypatch, ["--config", str(config), str(archive)]) == 0

    assert len(trashed) == 1
    assert _read(tmp_path / "sample.zip") == {"a.txt": b"first", "empty.txt": b""}


def _make_item(path: pathlib.Path, kind: str) -> None:
    if kind == "fifo":
        if sys.platform == "win32":
            pytest.skip("名前付きパイプをフォルダに置けない")
        os.mkfifo(path)
        return
    target = path.parent.parent / "outside"
    if kind == "directory":
        target.mkdir()
        (target / "inside.txt").write_bytes(b"inside")
    try:
        path.symlink_to(target, target_is_directory=kind == "directory")
    except OSError as error:
        pytest.skip(f"シンボリックリンクを作れない: {error}")


@pytest.mark.parametrize(
    ("kind", "reason"),
    [("broken", "リンク先がない"), ("directory", "フォルダを指すリンク"), ("fifo", "通常のファイルではない")],
)
def test_folder_item_that_cannot_be_copied_keeps_the_original(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trashed: list[str],
    kind: str,
    reason: str,
) -> None:
    folder = tmp_path / "sample"
    folder.mkdir()
    (folder / "a.txt").write_bytes(b"first")
    _make_item(folder / "item", kind)

    assert _run_main(monkeypatch, [str(folder)]) == 1

    assert not trashed
    assert {path.name for path in (tmp_path / "bk" / "sample").iterdir()} == {"a.txt", "item"}
    assert _read(tmp_path / "sample.zip") == {"a.txt": b"first"}
    assert any("item" in message and reason in message for message in caplog.messages)


@pytest.mark.parametrize("kind", ["broken", "directory", "fifo"])
def test_excluded_folder_items_are_not_failures(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, trashed: list[str], kind: str
) -> None:
    folder = tmp_path / "sample"
    folder.mkdir()
    (folder / "a.txt").write_bytes(b"first")
    _make_item(folder / "item.tmp", kind)
    config = tmp_path / "config.yaml"
    config.write_text("ignore_files:\n  - '*.tmp'\nignore_dirs:\n  - 'item*'\n", encoding="utf-8")

    assert _run_main(monkeypatch, ["--config", str(config), str(folder)]) == 0

    assert len(trashed) == 1
    assert _read(tmp_path / "sample.zip") == {"a.txt": b"first"}


def test_relative_link_outside_the_folder_does_not_take_another_file(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, trashed: list[str]
) -> None:
    folder = tmp_path / "sample"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_bytes(b"first")
    (tmp_path / "x.txt").write_bytes(b"right")
    (tmp_path / "bk").mkdir()
    (tmp_path / "bk" / "x.txt").write_bytes(b"wrong")
    try:
        (folder / "outside.txt").symlink_to(pathlib.Path("..", "x.txt"))
        (folder / "sub" / "inside.txt").symlink_to(pathlib.Path("..", "a.txt"))
        (folder / "absolute.txt").symlink_to(tmp_path / "x.txt")
    except OSError as error:
        pytest.skip(f"シンボリックリンクを作れない: {error}")

    assert _run_main(monkeypatch, [str(folder)]) == 1

    assert not trashed
    assert _read(tmp_path / "sample.zip") == {"a.txt": b"first", "absolute.txt": b"right", "sub/inside.txt": b"first"}
    assert any("outside.txt" in message and "フォルダの外" in message for message in caplog.messages)


@pytest.mark.parametrize("excluded", [False, True])
def test_link_through_another_link_does_not_take_another_file(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trashed: list[str],
    excluded: bool,
) -> None:
    folder = tmp_path / "sample"
    folder.mkdir()
    (folder / "ok.txt").write_bytes(b"ok")
    for directory, content in ((tmp_path, b"right"), (tmp_path / "bk", b"wrong")):
        (directory / "other").mkdir(parents=True)
        (directory / "x").write_bytes(content)
        (directory / "other" / "y.txt").write_bytes(content)
    try:
        (folder / "link").symlink_to(pathlib.Path("..", "x"))
        (folder / "visible.txt").symlink_to("link")
        (folder / "dir").symlink_to(pathlib.Path("..", "other"), target_is_directory=True)
        (folder / "inner.txt").symlink_to(pathlib.Path("dir", "y.txt"))
        (folder / "again.txt").symlink_to("same.txt")
        (folder / "same.txt").symlink_to("ok.txt")
    except OSError as error:
        pytest.skip(f"シンボリックリンクを作れない: {error}")
    config = tmp_path / "config.yaml"
    config.write_text("ignore_files:\n  - link\n" if excluded else "{}", encoding="utf-8")

    assert _run_main(monkeypatch, ["--config", str(config), str(folder)]) == 1

    assert not trashed
    assert _read(tmp_path / "sample.zip") == {"ok.txt": b"ok", "again.txt": b"ok", "same.txt": b"ok"}
    failed = {name for name in ("link", "visible.txt", "dir", "inner.txt") if any(f":: {name}:" in m for m in caplog.messages)}
    assert failed == {"visible.txt", "dir", "inner.txt"} | (set() if excluded else {"link"})


def test_unnamed_entry_keeps_the_original(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, trashed: list[str]
) -> None:
    archive = tmp_path / "sample.zip"
    _write(archive, [_FIRST, ("name", b"lost", None)])
    archive.write_bytes(archive.read_bytes().replace(b"name", b"\0ame"))

    assert _run_main(monkeypatch, [str(archive)]) == 1

    assert not trashed
    assert _read(archive) == {"a.txt": b"first"}
    assert any("項目名が空" in message for message in caplog.messages)


@pytest.mark.parametrize(
    ("rendered", "damaged", "code", "reason"),
    [(2, False, 0, ""), (2, True, 1, "Syntax Error"), (1, False, 1, "2ページのうち1ページ"), (0, False, 1, "1枚も")],
)
def test_damaged_pdf_keeps_the_original(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trashed: list[str],
    rendered: int,
    damaged: bool,
    code: int,
    reason: str,
) -> None:
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(b"%PDF-1.4 original")

    def convert(_path: str, *, size: object, strict: bool = False) -> list[PIL.Image.Image]:
        del size
        if damaged and strict:
            raise pdf2image.exceptions.PDFSyntaxError("Syntax Error: Could not find start of jpeg data\n")
        return [PIL.Image.new("RGB", (4, 4), "white") for _ in range(rendered)]

    monkeypatch.setattr(repack_archive, "convert_from_path", convert)
    monkeypatch.setattr(repack_archive, "pdfinfo_from_path", lambda _path: {"Pages": 2})

    assert _run_main(monkeypatch, [str(pdf)]) == code

    assert len(trashed) == (code == 0)
    kept = pdf if rendered == 0 else tmp_path / "bk" / "book.pdf"
    assert kept.read_bytes() == b"%PDF-1.4 original"
    assert (tmp_path / "book.zip").exists() == (rendered > 0)
    if reason:
        assert any("book.pdf" in message and reason in message for message in caplog.messages)
