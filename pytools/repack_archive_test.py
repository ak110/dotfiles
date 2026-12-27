import contextlib
import os
import pathlib
import subprocess
import sys
import threading
import types
import typing
import zipfile

import pytest

from pytools import repack_archive
from pytools._internal.repack_archive_test_helpers import _make_tar, _make_zip, _png_bytes, _run_main, _zip_entries


def _make_source(tmp_path: pathlib.Path, source_kind: str, files: dict[str, bytes]) -> pathlib.Path:
    source = tmp_path / ("book" if source_kind == "directory" else f"book.{source_kind}")
    if source_kind == "directory":
        for name, content in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
    elif source_kind == "tar":
        _make_tar(source, files)
    else:
        _make_zip(source, files)
    return source


class TestConditionalDirectoryExclusion:
    @pytest.mark.parametrize("source_kind", ["zip", "tar", "directory"])
    def test_sibling_conditions_apply_before_flattening(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source_kind: str
    ) -> None:
        files = {
            "cover.txt": b"cover",
            "series/one/JpG/drop.txt": b"drop",
            "series/one/PNG/keep.txt": b"keep",
            "series/two/jpg/keep.txt": b"keep",
            "series/three/png": b"file",
            "series/three/jpg/keep.txt": b"keep",
            "raw/drop.txt": b"drop",
            "tiff/keep.txt": b"keep",
            "trash/drop.txt": b"drop",
        }
        source = _make_source(tmp_path, source_kind, files)
        config = tmp_path / "rules.yaml"
        config.write_text(
            "ignore_dirs:\n"
            "  - '^trash$'\n"
            "  - pattern: '^jp(g|eg)$'\n"
            "    if_sibling: '^png$'\n"
            "  - pattern: '^raw$'\n"
            "    if_sibling: '^tiff$'\n",
            encoding="utf-8",
        )

        create_path = repack_archive._create_extraction_path
        copy_file = repack_archive.shutil.copy2

        def check_extraction(dest: pathlib.Path, normalized: str, *, is_dir: bool) -> pathlib.Path | None:
            assert normalized not in {"series/one/JpG/drop.txt", "raw/drop.txt", "trash/drop.txt"}
            return create_path(dest, normalized, is_dir=is_dir)

        def check_copy(source_path: pathlib.Path, dest: pathlib.Path) -> str | pathlib.Path:
            assert source_path.name != "drop.txt"
            return copy_file(source_path, dest)

        monkeypatch.setattr(repack_archive, "_create_extraction_path", check_extraction)
        monkeypatch.setattr(repack_archive.shutil, "copy2", check_copy)
        assert _run_main(monkeypatch, ["--no-trash", "--config", str(config), str(source)]) == 0
        assert _zip_entries(tmp_path / "book.zip") == {
            "cover.txt",
            "series/one/PNG/keep.txt",
            "series/two/jpg/keep.txt",
            "series/three/png",
            "series/three/jpg/keep.txt",
            "tiff/keep.txt",
        }

    def test_mutual_conditions_use_original_tree_and_restore_empty_result(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "book.zip"
        _make_zip(source, {"jpg/a.txt": b"a", "png/b.txt": b"b"})
        original = source.read_bytes()
        config = tmp_path / "rules.yaml"
        config.write_text(
            "ignore_dirs:\n  - pattern: '^jpg$'\n    if_sibling: '^png$'\n  - pattern: '^png$'\n    if_sibling: '^jpg$'\n",
            encoding="utf-8",
        )
        assert _run_main(monkeypatch, ["--no-trash", "--config", str(config), str(source)]) == 1
        assert source.read_bytes() == original

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_directory_does_not_count_itself_as_sibling(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
    ) -> None:
        source = tmp_path / "book.zip"
        _make_zip(source, {"jpg/keep.txt": b"keep"})
        original = source.read_bytes()
        config = tmp_path / "rules.yaml"
        config.write_text("ignore_dirs: [{pattern: '^jpg$', if_sibling: '^jpg$'}]\n", encoding="utf-8")
        arguments = ["--no-trash", "--config", str(config), str(source)]
        if dry_run:
            arguments.append("--dry-run")
        assert _run_main(monkeypatch, arguments) == 0
        if dry_run:
            assert source.read_bytes() == original
        else:
            assert _zip_entries(source) == {"keep.txt"}


class TestPreflight:
    def test_output_collision_detected(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        a = tmp_path / "foo.zip"
        b = tmp_path / "foo.cbz"
        _make_zip(a, {"a.txt": b"a"})
        _make_zip(b, {"b.txt": b"b"})
        monkeypatch.setattr(sys, "argv", ["repack-archive", "--no-trash", str(a), str(b)])
        with pytest.raises(ValueError, match="出力 ZIP が衝突"):
            repack_archive.main()

    def test_backup_exists_error(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"
        _make_zip(archive, {"a.txt": b"a"})
        (tmp_path / "bk").mkdir()
        (tmp_path / "bk" / "foo.zip").write_bytes(b"existing")
        monkeypatch.setattr(sys, "argv", ["repack-archive", "--no-trash", str(archive)])
        with pytest.raises(FileExistsError):
            repack_archive.main()

    def test_existing_output_rejected_when_path_differs(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "book"
        src.mkdir()
        (src / "01.txt").write_bytes(b"1")
        (tmp_path / "book.zip").write_bytes(b"existing")
        monkeypatch.setattr(sys, "argv", ["repack-archive", "--no-trash", str(src)])
        with pytest.raises(FileExistsError):
            repack_archive.main()

    def test_same_path_output_not_rejected(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"
        _make_zip(archive, {"a.txt": b"a"})

        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0


class TestProcessArchive:
    def test_basic_repack(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "sample.zip"
        _make_zip(
            archive,
            {
                "img1.txt": b"one",
                "img2.txt": b"two",
            },
        )
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        output = tmp_path / "sample.zip"
        assert output.exists()
        entries = _zip_entries(output)
        assert entries == {"img1.txt", "img2.txt"}
        assert (tmp_path / "bk" / "sample.zip").exists()

    def test_ignore_files_skips_extraction(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"
        _make_zip(
            archive,
            {
                "keep.txt": b"k",
                "drop.pdf": b"p",
                "Thumbs.db": b"d",
            },
        )
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_files: ['*.pdf', 'Thumbs.db']\n", encoding="utf-8")
        exit_code = _run_main(
            monkeypatch,
            ["--no-trash", "--config", str(config_yaml), str(archive)],
        )
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "foo.zip")
        assert entries == {"keep.txt"}

    def test_ignore_dirs_are_removed_after_flattening(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"
        _make_zip(
            archive,
            {
                "keep/a.txt": b"a",
                "NoText/b.txt": b"b",
                "PDF/c.txt": b"c",
            },
        )
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_dirs: ['No[-_ ]?Te?xt', '^PDF$']\n", encoding="utf-8")
        exit_code = _run_main(
            monkeypatch,
            ["--no-trash", "--config", str(config_yaml), str(archive)],
        )
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "foo.zip")

        assert entries == {"a.txt"}

    def test_ignore_dir_only_archive_promotes_contents_before_removal(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        archive = tmp_path / "foo.zip"
        _make_zip(archive, {"NoText/b.txt": b"b"})
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_dirs: ['No[-_ ]?Te?xt']\n", encoding="utf-8")

        exit_code = _run_main(monkeypatch, ["--no-trash", "--config", str(config_yaml), str(archive)])

        assert exit_code == 0
        assert _zip_entries(tmp_path / "foo.zip") == {"b.txt"}

    def test_ignore_dirs_are_removed_after_flattening_for_libarchive(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        archive = tmp_path / "foo.tar"
        _make_tar(
            archive,
            {
                "keep/a.txt": b"a",
                "NoText/b.txt": b"b",
            },
        )
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_dirs: ['No[-_ ]?Te?xt']\n", encoding="utf-8")

        exit_code = _run_main(monkeypatch, ["--no-trash", "--config", str(config_yaml), str(archive)])

        assert exit_code == 0
        assert _zip_entries(tmp_path / "foo.zip") == {"a.txt"}

    def test_ignore_dir_only_archive_promotes_contents_for_libarchive(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        archive = tmp_path / "foo.tar"
        _make_tar(archive, {"NoText/b.txt": b"b"})
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_dirs: ['No[-_ ]?Te?xt']\n", encoding="utf-8")

        exit_code = _run_main(monkeypatch, ["--no-trash", "--config", str(config_yaml), str(archive)])

        assert exit_code == 0
        assert _zip_entries(tmp_path / "foo.zip") == {"b.txt"}

    def test_flatten_single_root(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"
        _make_zip(
            archive,
            {
                "sub/01.txt": b"1",
                "sub/02.txt": b"2",
            },
        )
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "foo.zip")
        assert entries == {"01.txt", "02.txt"}

    def test_flatten_nested_single_root(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"
        _make_zip(
            archive,
            {
                "a/b/c/01.txt": b"1",
                "a/b/c/02.txt": b"2",
            },
        )
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "foo.zip")
        assert entries == {"01.txt", "02.txt"}

    def test_flatten_empty_sibling_after_ignore(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Series/", b"")
            zf.writestr("Series/Vol01/", b"")
            zf.writestr("Series/Vol02/", b"")
            zf.writestr("Series/Vol01/001.txt", b"content")
            zf.writestr("Series/Vol02/Thumbs.db", b"junk")
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_files: ['Thumbs.db']\n", encoding="utf-8")
        exit_code = _run_main(
            monkeypatch,
            ["--no-trash", "--config", str(config_yaml), str(archive)],
        )
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "foo.zip")
        assert entries == {"001.txt"}

    def test_flatten_name_collision(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"
        _make_zip(
            archive,
            {
                "foo/foo/bar.txt": b"data",
            },
        )
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "foo.zip")
        assert entries == {"bar.txt"}

    def test_multiple_roots_preserved(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"
        _make_zip(
            archive,
            {
                "a/01.txt": b"1",
                "b/02.txt": b"2",
            },
        )
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        entries = _zip_entries(tmp_path / "foo.zip")
        assert entries == {"a/01.txt", "b/02.txt"}

    def test_rename_rules_apply_to_archive_stem(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        pattern_file = tmp_path / "rules.txt"
        pattern_file.write_text("^foo$\tbar\n", encoding="utf-8")
        archive = tmp_path / "foo.zip"
        _make_zip(
            archive,
            {
                "img_01.txt": b"1",
                "img_02.txt": b"2",
            },
        )
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("rename_rules:\n  - pattern_file: rules.txt\n", encoding="utf-8")
        exit_code = _run_main(
            monkeypatch,
            ["--no-trash", "--config", str(config_yaml), str(archive)],
        )
        assert exit_code == 0
        assert (tmp_path / "bar.zip").exists()
        assert not (tmp_path / "foo.zip").exists()

        assert (tmp_path / "bk" / "foo.zip").exists()

    def test_rename_rules_do_not_apply_to_inner_entries(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        pattern_file = tmp_path / "rules.txt"
        pattern_file.write_text("^img_\t\n", encoding="utf-8")
        archive = tmp_path / "foo.zip"
        _make_zip(
            archive,
            {
                "img_dir/img_01.txt": b"1",
                "img_dir/img_02.txt": b"2",
                "other.txt": b"3",
            },
        )
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("rename_rules:\n  - pattern_file: rules.txt\n", encoding="utf-8")
        exit_code = _run_main(
            monkeypatch,
            ["--no-trash", "--config", str(config_yaml), str(archive)],
        )
        assert exit_code == 0

        entries = _zip_entries(tmp_path / "foo.zip")

        assert entries == {"img_dir/img_01.txt", "img_dir/img_02.txt", "other.txt"}

    def test_natsort_order_in_output_zip(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"

        _make_zip(
            archive,
            {
                "100.txt": b"hundred",
                "010.txt": b"ten",
                "001.txt": b"one",
                "020.txt": b"twenty",
                "002.txt": b"two",
            },
        )
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        with zipfile.ZipFile(tmp_path / "foo.zip") as zf:
            ordered = [info.filename for info in zf.infolist()]
        assert ordered == ["001.txt", "002.txt", "010.txt", "020.txt", "100.txt"]


class TestUncompressedZip:
    def test_output_is_uncompressed(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        archive = tmp_path / "foo.zip"
        _make_zip(archive, {"x.txt": b"hello world " * 100})
        exit_code = _run_main(monkeypatch, ["--no-trash", str(archive)])
        assert exit_code == 0
        with zipfile.ZipFile(tmp_path / "foo.zip") as zf:
            info = zf.getinfo("x.txt")
            assert info.compress_type == zipfile.ZIP_STORED


class TestProcessDirectory:
    @pytest.mark.parametrize("kind", ["file", "symlink"])
    def test_preserve_zip_tmp_on_success(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
        source = _make_source(tmp_path, "directory", {"page.txt": b"page"})
        existing = tmp_path / "book.zip.tmp"
        notes = tmp_path / "notes.txt" if kind == "symlink" else existing
        notes.write_bytes(b"previous")
        if kind == "symlink":
            try:
                existing.symlink_to(notes.name)
            except OSError as exc:
                pytest.skip(f"実リンク作成権限なし: {exc}")

        assert _run_main(monkeypatch, ["--no-trash", str(source)]) == 0
        assert notes.read_bytes() == b"previous"
        if kind == "symlink":
            assert existing.readlink() == pathlib.Path(notes.name)
        output = tmp_path / "book.zip"
        assert not output.is_symlink()
        with zipfile.ZipFile(output) as archive:
            assert archive.read("page.txt") == b"page"

    @pytest.mark.parametrize("kind", ["file", "directory"])
    def test_preserve_zip_tmp_before_writing(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
        source = tmp_path / "book"
        source.mkdir()
        existing = tmp_path / "book.zip.tmp"
        if kind == "directory":
            existing.mkdir()
            existing /= "notes.txt"
        existing.write_bytes(b"previous")

        assert _run_main(monkeypatch, ["--no-trash", str(source)]) == 1
        assert source.is_dir()
        assert existing.read_bytes() == b"previous"
        assert not (tmp_path / "book.zip").exists()

    def test_directory_input(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "book"
        src.mkdir()
        (src / "01.txt").write_bytes(b"1")
        (src / "02.txt").write_bytes(b"2")
        (src / "unused.pdf").write_bytes(b"pdf")
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_files: ['*.pdf']\n", encoding="utf-8")
        exit_code = _run_main(
            monkeypatch,
            ["--no-trash", "--config", str(config_yaml), str(src)],
        )
        assert exit_code == 0
        assert (tmp_path / "book.zip").exists()
        entries = _zip_entries(tmp_path / "book.zip")
        assert entries == {"01.txt", "02.txt"}

        assert (tmp_path / "bk" / "book").exists()
        assert not src.exists()

    def test_directory_with_timestamp_before_zip_epoch(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        source = _make_source(tmp_path, "directory", {"old.txt": b"old"})
        os.utime(source / "old.txt", (0, 0))

        assert _run_main(monkeypatch, ["--no-trash", str(source)]) == 0
        assert _zip_entries(tmp_path / "book.zip") == {"old.txt"}

    @pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
    def test_stop_while_writing_zip_restores_source(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
    ) -> None:
        source = _make_source(tmp_path, "directory", {"page.txt": b"page"})
        existing = tmp_path / "book.zip.tmp"
        existing.write_bytes(b"previous")

        def stop(*_args: object, **_kwargs: object) -> None:
            raise error

        monkeypatch.setattr(zipfile.ZipFile, "write", stop)
        with pytest.raises(KeyboardInterrupt) if error is KeyboardInterrupt else contextlib.nullcontext():
            assert _run_main(monkeypatch, ["--no-trash", str(source)]) == 1

        assert (source / "page.txt").read_bytes() == b"page"
        assert existing.read_bytes() == b"previous"
        assert {path.name for path in tmp_path.iterdir()} == {"book", "bk", "book.zip.tmp"}

    def test_directory_ignore_dirs_are_removed_between_flattening_passes(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        src = tmp_path / "book"
        (src / "keep").mkdir(parents=True)
        (src / "NoText").mkdir()
        (src / "keep" / "01.txt").write_bytes(b"1")
        (src / "NoText" / "drop.txt").write_bytes(b"drop")
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_dirs: ['No[-_ ]?Te?xt']\n", encoding="utf-8")

        exit_code = _run_main(monkeypatch, ["--no-trash", "--config", str(config_yaml), str(src)])

        assert exit_code == 0
        assert _zip_entries(tmp_path / "book.zip") == {"01.txt"}

    def test_directory_ignore_dir_only_promotes_contents(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        src = tmp_path / "book"
        (src / "NoText").mkdir(parents=True)
        (src / "NoText" / "01.txt").write_bytes(b"1")
        config_yaml = tmp_path / "repack-archive.yaml"
        config_yaml.write_text("ignore_dirs: ['No[-_ ]?Te?xt']\n", encoding="utf-8")

        exit_code = _run_main(monkeypatch, ["--no-trash", "--config", str(config_yaml), str(src)])

        assert exit_code == 0
        assert _zip_entries(tmp_path / "book.zip") == {"01.txt"}

    def test_directory_input_send2trash(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        trashed: list[str] = []
        monkeypatch.setattr(
            "pytools.repack_archive.send2trash.send2trash",
            lambda path: trashed.append(str(path)),
        )
        src = tmp_path / "book"
        src.mkdir()
        (src / "01.txt").write_bytes(b"1")
        (src / "02.txt").write_bytes(b"2")
        exit_code = _run_main(monkeypatch, [str(src)])
        assert exit_code == 0
        assert len(trashed) == 1
        assert trashed[0].endswith("book")


class TestIgnoredWrapperFallback:
    @pytest.mark.parametrize("source_kind", ["zip", "tar", "directory"])
    def test_ignored_wrapper_is_kept_when_kept_side_fails(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source_kind: str
    ) -> None:
        source = _make_source(
            tmp_path, source_kind, {"wrapper/trash/keep.txt": b"valid content", "wrapper/broken.png": _png_bytes()[:40]}
        )
        original = None if source_kind == "directory" else source.read_bytes()
        config = tmp_path / "rules.yaml"
        config.write_text("ignore_dirs: ['^trash$']\n", encoding="utf-8")
        trashed: list[str] = []
        monkeypatch.setattr(repack_archive.send2trash, "send2trash", trashed.append)

        assert _run_main(monkeypatch, ["--config", str(config), str(source)]) == 1

        assert not trashed
        backup = tmp_path / "bk" / source.name
        if original is None:
            assert (backup / "wrapper" / "trash" / "keep.txt").read_bytes() == b"valid content"
        else:
            assert backup.read_bytes() == original
        with zipfile.ZipFile(tmp_path / "book.zip") as output:
            assert output.namelist() == ["keep.txt"]
            assert output.read("keep.txt") == b"valid content"

    @pytest.mark.parametrize("source_kind", ["zip", "tar", "directory"])
    def test_ignored_wrapper_branch_is_not_extracted_when_kept_side_succeeds(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source_kind: str
    ) -> None:
        source = _make_source(tmp_path, source_kind, {"wrapper/trash/keep.txt": b"drop", "wrapper/page.txt": b"page"})
        config = tmp_path / "rules.yaml"
        config.write_text("ignore_dirs: ['^trash$']\n", encoding="utf-8")
        create_path = repack_archive._create_extraction_path
        copy_file = repack_archive.shutil.copy2

        def check_extraction(dest: pathlib.Path, normalized: str, *, is_dir: bool) -> pathlib.Path | None:
            assert "trash" not in pathlib.PurePosixPath(normalized).parts
            return create_path(dest, normalized, is_dir=is_dir)

        def check_copy(source_path: pathlib.Path, dest: pathlib.Path) -> str | pathlib.Path:
            assert source_path.name != "keep.txt"
            return copy_file(source_path, dest)

        monkeypatch.setattr(repack_archive, "_create_extraction_path", check_extraction)
        monkeypatch.setattr(repack_archive.shutil, "copy2", check_copy)

        assert _run_main(monkeypatch, ["--no-trash", "--config", str(config), str(source)]) == 0
        assert _zip_entries(tmp_path / "book.zip") == {"page.txt"}


class TestParallelTargets:
    def test_jobs_limit_runs_two_targets_at_once(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        timeout = 10
        targets = [tmp_path / f"{name}.cbz" for name in ("a", "b", "c")]
        for target in targets:
            _make_zip(target, {"keep.txt": target.stem.encode()})
        started = {target.name: threading.Event() for target in targets}
        release = {target.name: threading.Event() for target in targets}
        finished: list[str] = []
        started_after: dict[str, list[str]] = {}
        saturated = threading.Event()

        class BoundedPool:
            def __init__(self, *, max_workers: int, **_kwargs: object) -> None:
                self.slots = threading.BoundedSemaphore(max_workers)
                self.threads: list[threading.Thread] = []

            def __enter__(self) -> typing.Self:
                return self

            def __exit__(self, *_exc: object) -> None:
                for thread in self.threads:
                    thread.join(timeout)

            def map(self, worker: typing.Callable[[pathlib.Path], object], items: list[pathlib.Path]) -> list[object]:
                results: dict[int, object] = {}
                for index, item in enumerate(items):
                    if not self.slots.acquire(blocking=False):
                        saturated.set()
                        assert self.slots.acquire(timeout=timeout)

                    def run(index: int = index, item: pathlib.Path = item) -> None:
                        try:
                            results[index] = worker(item)
                        finally:
                            self.slots.release()

                    thread = threading.Thread(target=run)
                    self.threads.append(thread)
                    thread.start()
                    assert started[item.name].wait(timeout)
                saturated.set()
                for thread in self.threads:
                    thread.join(timeout)
                return [results[index] for index in range(len(items))]

        def process(target: pathlib.Path, **_kwargs: object) -> list[repack_archive.EntryFailure]:
            started_after[target.name] = list(finished)
            started[target.name].set()
            assert release[target.name].wait(timeout)
            finished.append(target.name)
            return []

        monkeypatch.setattr(repack_archive.concurrent.futures, "ProcessPoolExecutor", BoundedPool)
        monkeypatch.setattr(repack_archive, "_process_target", process)
        exit_codes: list[int] = []
        runner = threading.Thread(
            target=lambda: exit_codes.append(_run_main(monkeypatch, ["--jobs", "2", "--no-trash", *map(str, targets)]))
        )
        runner.start()
        try:
            assert started["a.cbz"].wait(timeout)
            assert started["b.cbz"].wait(timeout)
            assert saturated.wait(timeout)
            assert not started["c.cbz"].is_set()
            release["a.cbz"].set()
            assert started["c.cbz"].wait(timeout)
        finally:
            for event in release.values():
                event.set()
            runner.join(timeout)

        assert not runner.is_alive()
        assert exit_codes == [0]
        assert started_after["c.cbz"] == ["a.cbz"]

    def test_parallel_cli_continues_after_failed_target(self, tmp_path: pathlib.Path) -> None:
        first = tmp_path / "first.cbz"
        second = tmp_path / "second.cbz"
        broken = tmp_path / "broken.cbz"
        _make_zip(first, {"first.txt": b"first"})
        _make_tar(second, {"second.txt": b"second"})
        original = b"PK\x03\x04truncated"
        broken.write_bytes(original)

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytools._internal.repack_archive_cli",
                "--jobs",
                "2",
                "--no-trash",
                str(first),
                str(broken),
                str(second),
            ],
            capture_output=True,
            check=False,
        )

        assert result.returncode == 1, result.stderr.decode(errors="replace")
        assert broken.read_bytes() == original
        assert _zip_entries(tmp_path / "first.zip") == {"first.txt"}
        assert _zip_entries(tmp_path / "second.zip") == {"second.txt"}
        assert (tmp_path / "bk" / first.name).is_file()
        assert (tmp_path / "bk" / second.name).is_file()

    def test_parallel_sends_same_basename_backups_to_trash_in_caller(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sources = [tmp_path / folder / "book.cbz" for folder in ("one", "two")]
        backups = []
        for source in sources:
            source.parent.mkdir()
            _make_zip(source, {"keep.txt": source.parent.name.encode()})
            backups.append(source.parent / "bk" / source.name)
        received: list[pathlib.Path] = []
        in_worker = False

        def run_workers(
            worker: typing.Callable[[pathlib.Path], object], targets: list[pathlib.Path]
        ) -> typing.Iterator[object]:
            nonlocal in_worker
            for target in targets:
                in_worker = True
                try:
                    result = worker(target)
                finally:
                    in_worker = False
                yield result

        @contextlib.contextmanager
        def pool(**_kwargs: object) -> typing.Generator[types.SimpleNamespace]:
            yield types.SimpleNamespace(map=run_workers)

        def trash_in_caller(path: str) -> None:
            assert not in_worker
            received.append(pathlib.Path(path))
            assert all(backup.is_file() for backup in backups)

        monkeypatch.setattr(repack_archive.concurrent.futures, "ProcessPoolExecutor", pool)
        monkeypatch.setattr(repack_archive.send2trash, "send2trash", trash_in_caller)

        assert _run_main(monkeypatch, ["--jobs", "2", *map(str, sources)]) == 0

        assert received == backups
        for original, backup in zip(sources, backups, strict=True):
            with zipfile.ZipFile(backup) as zf, zipfile.ZipFile(original.with_suffix(".zip")) as output:
                expected = original.parent.name.encode()
                assert zf.read("keep.txt") == expected
                assert output.read("keep.txt") == expected

    @pytest.mark.parametrize("jobs", ["1", "2"])
    @pytest.mark.parametrize("duplicate", [False, True])
    def test_shared_backup_path_collision_rejected_before_moving_targets(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, jobs: str, duplicate: bool
    ) -> None:
        first = tmp_path / "one" / "book.zip"
        second = first if duplicate else tmp_path / "two" / "book.zip"
        originals = {}
        for target in {first, second}:
            target.parent.mkdir()
            _make_zip(target, {"keep.txt": target.parent.name.encode()})
            originals[target] = target.read_bytes()
        backup = first.parent / "bk" if duplicate else tmp_path / "backup"
        options = [] if duplicate else ["--backup-dir", str(backup)]
        monkeypatch.setattr(
            sys,
            "argv",
            ["repack-archive", "--no-trash", "--jobs", jobs, *options, str(first), str(second)],
        )

        with pytest.raises(ValueError, match="対象パスが重なります"):
            repack_archive.main()

        assert not backup.exists()
        for target, original in originals.items():
            assert target.read_bytes() == original
