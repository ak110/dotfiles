import io
import pathlib
import stat
import tarfile
import warnings
import zipfile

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
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, data if link is None else b"a.txt")
        return
    with tarfile.open(path, "w") as tar:
        for name, data, link in entries:
            member = tarfile.TarInfo(name)
            if link is None:
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
            else:
                member.type = tarfile.LNKTYPE if link == "hard" else tarfile.SYMTYPE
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
