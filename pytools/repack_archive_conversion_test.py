import io
import logging
import pathlib
import shutil
import zipfile

import PIL.Image
import pytest

from pytools import repack_archive
from pytools._internal.repack_archive_test_helpers import (
    _cgbi_png_bytes,
    _make_input,
    _make_pdf,
    _make_tar,
    _make_zip,
    _png_bytes_with_corrupt_text,
    _run_main,
    _snapshot,
    _zip_entries,
)


class TestImageConversionBackupRetention:
    @pytest.mark.cpu_limit(
        1.5, reason="実PNGのCRC異常をPillowで読みZIP更新と原本保持まで確かめる最小2エントリ（Linux CI CPU0.611秒）"
    )
    def test_corrupt_text_png_warning_keeps_backup(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        trashed: list[str] = []
        monkeypatch.setattr(
            "pytools.repack_archive.send2trash.send2trash",
            lambda path: trashed.append(str(path)),
        )
        archive = tmp_path / "sample.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("img.png", _png_bytes_with_corrupt_text())

            zf.writestr("readme.txt", b"hello")
        exit_code = _run_main(monkeypatch, [str(archive)])
        assert exit_code == 0

        entries = _zip_entries(tmp_path / "sample.zip")
        assert "img.jpg" in entries

        assert (tmp_path / "bk" / "sample.zip").exists()
        assert not trashed

    @pytest.mark.parametrize("original", [b"not a PNG file at all", _cgbi_png_bytes()], ids=["unknown", "cgbi"])
    def test_unreadable_image_is_kept_and_retains_backup(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        original: bytes,
    ) -> None:
        trashed: list[str] = []
        monkeypatch.setattr(
            "pytools.repack_archive.send2trash.send2trash",
            lambda path: trashed.append(str(path)),
        )
        archive = tmp_path / "sample.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("img.png", original)
            zf.writestr("readme.txt", b"hello")
        backup = archive.read_bytes()
        exit_code = _run_main(monkeypatch, [str(archive)])
        assert exit_code == 0
        assert not trashed
        assert (tmp_path / "bk" / "sample.zip").read_bytes() == backup

        with zipfile.ZipFile(archive) as zf:
            assert set(zf.namelist()) == {"readme.txt", "img.png"}
            assert zf.read("img.png") == original

    def test_kept_originals_stay_in_the_output_and_retain_backup(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        trashed: list[str] = []
        monkeypatch.setattr(
            "pytools.repack_archive.send2trash.send2trash",
            lambda path: trashed.append(str(path)),
        )
        frames = io.BytesIO()
        first, second = (PIL.Image.new("RGB", (16, 12), color=color) for color in ("red", "blue"))
        first.save(frames, format="GIF", save_all=True, append_images=[second])
        archive = tmp_path / "sample.zip"
        _make_zip(archive, {"a.gif": frames.getvalue(), "data.h5": b"\x89HDF\r\n\x1a\n" + bytes(64)})

        assert _run_main(monkeypatch, [str(archive)]) == 0

        assert _zip_entries(archive) == {"a.gif", "a.jpg", "data.h5"}
        assert (tmp_path / "bk" / "sample.zip").exists()
        assert not trashed

    def test_clean_run_trashes_backup(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        trashed: list[str] = []
        monkeypatch.setattr(
            "pytools.repack_archive.send2trash.send2trash",
            lambda path: trashed.append(str(path)),
        )
        archive = tmp_path / "sample.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
            transparent = io.BytesIO()
            PIL.Image.new("RGBA", (16, 16)).save(transparent, format="PNG")
            zf.writestr("img.png", transparent.getvalue())
            zf.writestr("readme.txt", b"hello")
        exit_code = _run_main(monkeypatch, [str(archive)])
        assert exit_code == 0

        assert len(trashed) == 1
        assert trashed[0].endswith("sample.zip")
        with zipfile.ZipFile(archive) as zf, PIL.Image.open(io.BytesIO(zf.read("img.jpg"))) as image:
            assert image.getpixel((0, 0)) == (255, 255, 255)


class TestMainFailureSummary:
    def test_failure_summary_lists_failed_targets(
        self,
        tmp_path: pathlib.Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        good = tmp_path / "good.zip"
        _make_zip(good, {"a.txt": b"a"})

        bad = tmp_path / "bad.zip"
        bad.write_bytes(b"not a zip file at all, totally garbage contents")

        monkeypatch.setattr("sys.argv", ["repack-archive", "--no-trash", str(good), str(bad)])
        caplog.set_level(logging.WARNING, logger=repack_archive.logger.name)
        with pytest.raises(SystemExit) as exc_info:
            repack_archive.main()
        assert exc_info.value.code == 1

        assert (tmp_path / "good.zip").exists()
        summary = "\n".join(r.getMessage() for r in caplog.records)
        assert "失敗したターゲット" in summary
        assert str(bad) in summary


class TestZeroTargetAfterFilter:
    def test_extract_zip_all_ignored_raises(
        self,
        tmp_path: pathlib.Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        good = tmp_path / "good.zip"
        _make_zip(good, {"keep.txt": b"k"})
        empty = tmp_path / "empty.zip"
        _make_zip(empty, {"drop.pdf": b"p"})
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_files: ['*.pdf']\n", encoding="utf-8")

        caplog.set_level(logging.WARNING, logger=repack_archive.logger.name)
        exit_code = _run_main(
            monkeypatch,
            ["--no-trash", "--config", str(config_yaml), str(good), str(empty)],
        )
        assert exit_code == 1

        assert _zip_entries(tmp_path / "good.zip") == {"keep.txt"}

        summary = "\n".join(r.getMessage() for r in caplog.records)
        assert "対象ファイルが0件のためスキップします" in summary
        assert str(empty) in summary

    def test_extract_with_libarchive_all_ignored_raises(
        self,
        tmp_path: pathlib.Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        good = tmp_path / "good.zip"
        _make_zip(good, {"keep.txt": b"k"})
        empty = tmp_path / "empty.tar"
        _make_tar(empty, {"drop.pdf": b"p"})
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_files: ['*.pdf']\n", encoding="utf-8")

        caplog.set_level(logging.WARNING, logger=repack_archive.logger.name)
        exit_code = _run_main(
            monkeypatch,
            ["--no-trash", "--config", str(config_yaml), str(good), str(empty)],
        )
        assert exit_code == 1
        assert _zip_entries(tmp_path / "good.zip") == {"keep.txt"}
        summary = "\n".join(r.getMessage() for r in caplog.records)
        assert "対象ファイルが0件のためスキップします" in summary
        assert str(empty) in summary

    def test_copy_filtered_all_ignored_raises(
        self,
        tmp_path: pathlib.Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        good = tmp_path / "good.zip"
        _make_zip(good, {"keep.txt": b"k"})
        empty_dir = tmp_path / "empty_book"
        empty_dir.mkdir()
        (empty_dir / "drop.pdf").write_bytes(b"p")
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_files: ['*.pdf']\n", encoding="utf-8")

        caplog.set_level(logging.WARNING, logger=repack_archive.logger.name)
        exit_code = _run_main(
            monkeypatch,
            ["--no-trash", "--config", str(config_yaml), str(good), str(empty_dir)],
        )
        assert exit_code == 1
        assert _zip_entries(tmp_path / "good.zip") == {"keep.txt"}
        summary = "\n".join(r.getMessage() for r in caplog.records)
        assert "対象ファイルが0件のためスキップします" in summary
        assert str(empty_dir) in summary

    def test_ignore_dirs_removal_to_zero_restores_original(
        self,
        tmp_path: pathlib.Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        archive = tmp_path / "empty.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("root/NoText/drop.txt", b"drop")
            zf.writestr("root/No_Text/also-drop.txt", b"drop")
        original = archive.read_bytes()
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_dirs: ['No[-_ ]?Te?xt']\n", encoding="utf-8")

        caplog.set_level(logging.WARNING, logger=repack_archive.logger.name)
        exit_code = _run_main(monkeypatch, ["--no-trash", "--config", str(config_yaml), str(archive)])

        assert exit_code == 1
        assert archive.read_bytes() == original
        assert archive.exists()
        assert "対象ファイルが0件のためスキップします" in "\n".join(r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("archive_kind", ["tar", "directory"])
    def test_ignore_dirs_removal_to_zero_restores_original_for_other_inputs(
        self,
        tmp_path: pathlib.Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        archive_kind: str,
    ) -> None:
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_dirs: ['No[-_ ]?Te?xt']\n", encoding="utf-8")
        if archive_kind == "tar":
            target = tmp_path / "empty.tar"
            _make_tar(
                target,
                {
                    "root/NoText/drop.txt": b"drop",
                    "root/No_Text/also-drop.txt": b"drop",
                },
            )
        else:
            target = tmp_path / "empty_book"
            (target / "root" / "NoText").mkdir(parents=True)
            (target / "root" / "No_Text").mkdir()
            (target / "root" / "NoText" / "drop.txt").write_bytes(b"drop")
            (target / "root" / "No_Text" / "also-drop.txt").write_bytes(b"drop")
        original = (
            target.read_bytes()
            if target.is_file()
            else sorted(
                (path.relative_to(target).as_posix(), path.read_bytes()) for path in target.rglob("*") if path.is_file()
            )
        )

        caplog.set_level(logging.WARNING, logger=repack_archive.logger.name)
        exit_code = _run_main(monkeypatch, ["--no-trash", "--config", str(config_yaml), str(target)])

        assert exit_code == 1
        if target.is_file():
            assert target.read_bytes() == original
        else:
            assert target.is_dir()
            assert (
                sorted((path.relative_to(target).as_posix(), path.read_bytes()) for path in target.rglob("*") if path.is_file())
                == original
            )
        assert "対象ファイルが0件のためスキップします" in "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.skipif(shutil.which("pdftoppm") is None, reason="Poppler (pdftoppm) 未導入")
class TestProcessPdf:
    @pytest.mark.cpu_limit(
        1.5, reason="実PDFの2ページで自然順と縮小有無の両境界を通し、実変換とZIP保存を確認する（Linux CI CPU0.526秒）"
    )
    def test_pdf_input_repacks_pages(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        pdf = tmp_path / "book.pdf"

        _make_pdf(pdf, [((600, 800), "white"), ((1200, 400), "red")])
        exit_code = _run_main(monkeypatch, ["--no-trash", str(pdf)])
        assert exit_code == 0
        output = tmp_path / "book.zip"
        assert output.exists()
        with zipfile.ZipFile(output) as zf:
            ordered = [info.filename for info in zf.infolist()]

        assert ordered == ["0001.jpg", "0002.jpg"]

        assert (tmp_path / "bk" / "book.pdf").exists()


class TestPreparationFailureRestoresOriginal:
    @pytest.mark.parametrize("kind", ["zip", "directory", "pdf"])
    def test_workdir_creation_failure_restores_original(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str
    ) -> None:
        target = _make_input(tmp_path, kind)
        original = _snapshot(target)

        def fail_make_temporary(*args: object, **kwargs: object) -> pathlib.Path:
            del args, kwargs
            raise OSError(36, "File name too long")

        monkeypatch.setattr(repack_archive.private_directory, "make_temporary", fail_make_temporary)
        exit_code = _run_main(monkeypatch, ["--no-trash", str(target)])

        assert exit_code == 1
        assert target.exists()
        assert _snapshot(target) == original
        assert not (tmp_path / "bk" / target.name).exists()

    @pytest.mark.parametrize(
        ("kind", "stage"),
        [("zip", "_extract_archive"), ("directory", "_copy_filtered"), ("pdf", "_render_pdf")],
    )
    def test_format_specific_preparation_failure_restores_original(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str, stage: str
    ) -> None:
        target = _make_input(tmp_path, kind)
        original = _snapshot(target)

        def fail_stage(*args: object, **kwargs: object) -> None:
            del args, kwargs
            raise OSError("準備段の失敗")

        monkeypatch.setattr(repack_archive, stage, fail_stage)
        exit_code = _run_main(monkeypatch, ["--no-trash", str(target)])

        assert exit_code == 1
        assert _snapshot(target) == original
        assert not (tmp_path / "bk" / target.name).exists()
        assert not list(tmp_path.glob(f"{repack_archive._WORKDIR_PREFIX}*"))
