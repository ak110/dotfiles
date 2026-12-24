import pathlib
import zipfile

import pytest

from pytools._internal.repack_archive_test_helpers import (
    _Cp932ZipInfo,
    _make_cp932_zip,
    _make_tar,
    _make_zip,
    _RawBytesZipInfo,
    _run_main,
    _zip_entries,
)


class TestBrokenZip:
    @pytest.mark.parametrize("truncate_bytes", [22, 23])
    def test_truncated_zip_raises(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, truncate_bytes: int) -> None:
        archive = tmp_path / "truncated.zip"
        _make_zip(archive, {"img1.txt": b"one", "img2.txt": b"two"})
        original = archive.read_bytes()
        assert len(original) > truncate_bytes
        archive.write_bytes(original[:-truncate_bytes])

        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 1

        assert archive.exists()
        assert not (tmp_path / "bk").exists()

        assert archive.stat().st_size == len(original) - truncate_bytes

    def test_non_pk_prefix_is_not_rejected(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        target = tmp_path / "garbage.zip"
        target.write_bytes(b"not a zip file at all")

        exit_code = _run_main(monkeypatch, ["--no-trash", str(target)])
        assert exit_code == 1


class TestFilenameEncoding:
    def test_cp932_zip_decodes_correctly(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "ja.zip"
        _make_cp932_zip(
            archive,
            {
                "あいう.txt": b"a",
                "フォルダ/項目.txt": b"b",
            },
        )
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "ja.zip")

        assert entries == {"あいう.txt", "フォルダ/項目.txt"}

    def test_mixed_ascii_and_utf8_zip(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "mixed.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("README.txt", b"readme")
            zf.writestr("日本語.txt", b"ja")
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "mixed.zip")
        assert entries == {"README.txt", "日本語.txt"}

    def test_sjis_backslash_byte_is_decoded_as_single_path_component(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        archive = tmp_path / "sjis.zip"
        _make_cp932_zip(
            archive,
            {
                "ソート/メモ.txt": b"x",
                "他.txt": b"y",
            },
        )
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "sjis.zip")
        assert entries == {"ソート/メモ.txt", "他.txt"}

    def test_cp932_and_utf8_mixed_zip(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "mixed.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr(_Cp932ZipInfo("ソート.txt"), b"a")
            zf.writestr("日本語.txt", b"u")
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "mixed.zip")
        assert entries == {"ソート.txt", "日本語.txt"}

    def test_null_byte_entry_is_truncated(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "nul.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr(_RawBytesZipInfo(b"bad\x00name.txt"), b"x")
            zf.writestr("safe.txt", b"y")
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "nul.zip")
        assert "bad" in entries
        assert "safe.txt" in entries

    def test_cp932_decode_failure_falls_back_per_entry(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "fallback.zip"
        raw_invalid = b"\x81\x39hi.txt"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr(_Cp932ZipInfo("和文.txt"), b"a")
            zf.writestr(_RawBytesZipInfo(raw_invalid), b"b")

            zf.writestr("safe.txt", b"c")
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "fallback.zip")
        cp437_fallback = raw_invalid.decode("cp437")
        assert entries == {"和文.txt", cp437_fallback, "safe.txt"}


class TestExtractZipPathSafety:
    def test_unsafe_paths_are_recorded_as_failures(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "unsafe.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("../escape.txt", b"e")
            zf.writestr("/abs.txt", b"a")
            zf.writestr("C:/win.txt", b"w")
            zf.writestr(_RawBytesZipInfo(b"\\back.txt"), b"b")
            zf.writestr("safe.txt", b"s")

        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 1

        entries = _zip_entries(tmp_path / "unsafe.zip")
        assert "safe.txt" in entries

        assert "../escape.txt" not in entries
        assert "/abs.txt" not in entries
        assert "C:/win.txt" not in entries

        assert not (tmp_path / "escape.txt").exists()


class TestExtractLibarchivePathSafety:
    @pytest.mark.parametrize(
        ("entry_path", "config_text"),
        [
            ("../escaped.txt", None),
            ("NoText/../../escaped.txt", "ignore_dirs: ['NoText']\n"),
        ],
    )
    def test_unsafe_paths_are_recorded_before_extraction(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        entry_path: str,
        config_text: str | None,
    ) -> None:
        archive = tmp_path / "unsafe.tar"
        _make_tar(archive, {entry_path: b"escaped", "safe.txt": b"safe"})
        args = ["--no-trash"]
        if config_text is not None:
            config_yaml = tmp_path / "repack-archive.yaml"
            config_yaml.write_text(config_text, encoding="utf-8")
            args.extend(["--config", str(config_yaml)])
        args.append(str(archive))

        exit_code = _run_main(monkeypatch, args)

        assert exit_code == 1
        assert not (tmp_path / "escaped.txt").exists()
        assert _zip_entries(tmp_path / "unsafe.zip") == {"safe.txt"}
