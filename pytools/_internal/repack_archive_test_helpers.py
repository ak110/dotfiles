import io
import pathlib
import struct
import sys
import tarfile
import zipfile
import zlib

import PIL.Image
import pytest

from pytools import repack_archive


def _make_zip(path: pathlib.Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _make_pdf(path: pathlib.Path, pages: list[tuple[tuple[int, int], str]]) -> None:
    images = [PIL.Image.new("RGB", size, color=color) for size, color in pages]
    images[0].save(path, "PDF", save_all=True, append_images=images[1:])


class _Cp932ZipInfo(zipfile.ZipInfo):
    """Python 標準の ``ZipInfo._encodeFilenameFlags`` は非 ASCII 名を UTF-8 に変換してbit 11 をセットする。
    pyfltr: allow-comment(外部制約)
    """

    def _encodeFilenameFlags(self) -> tuple[bytes, int]:
        return self.filename.encode("cp932"), self.flag_bits & ~0x800


def _make_cp932_zip(path: pathlib.Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in entries.items():
            zf.writestr(_Cp932ZipInfo(name), data)


class _RawBytesZipInfo(zipfile.ZipInfo):
    def __init__(self, raw_name: bytes) -> None:

        super().__init__(raw_name.decode("cp437"))
        self._raw_name = raw_name

    def _encodeFilenameFlags(self) -> tuple[bytes, int]:
        return self._raw_name, self.flag_bits & ~0x800


def _zip_entries(path: pathlib.Path) -> set[str]:
    with zipfile.ZipFile(path, "r") as zf:
        return set(zf.namelist())


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
) -> int:
    monkeypatch.setattr(sys, "argv", ["repack-archive", *args])
    with pytest.raises(SystemExit) as exc_info:
        repack_archive.main()
    code = exc_info.value.code
    assert isinstance(code, int)
    return code


def _png_bytes(size: tuple[int, int] = (50, 50), color: tuple[int, int, int] = (0, 255, 0)) -> bytes:
    buf = io.BytesIO()
    PIL.Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _cgbi_png_bytes() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    red_bgra = b"\x00\x00\xff\xff"
    rows = (b"\x00" + red_bgra * 16) * 16
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"CgBI", bytes.fromhex("50002002"))
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows, wbits=-15))
        + chunk(b"IEND", b"")
    )


def _png_bytes_with_corrupt_text() -> bytes:
    data = _png_bytes()
    pos = 8
    while pos < len(data):
        chunk_len = int.from_bytes(data[pos : pos + 4], "big")
        chunk_type = data[pos + 4 : pos + 8]
        if chunk_type == b"IHDR":
            after_ihdr = pos + 8 + chunk_len + 4
            text_data = b"Comment\x00broken"
            corrupt_chunk = struct.pack(">I", len(text_data)) + b"tEXt" + text_data + b"\x00\x00\x00\x00"
            return data[:after_ihdr] + corrupt_chunk + data[after_ihdr:]
        pos += 8 + chunk_len + 4
    raise AssertionError("IHDR が見つからない")


def _make_tar(path: pathlib.Path, entries: dict[str, bytes]) -> None:
    with tarfile.open(path, "w") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


def _snapshot(target: pathlib.Path) -> object:
    if target.is_file():
        return target.read_bytes()
    return sorted((path.relative_to(target).as_posix(), path.read_bytes()) for path in target.rglob("*") if path.is_file())


def _make_input(tmp_path: pathlib.Path, kind: str) -> pathlib.Path:
    if kind == "zip":
        target = tmp_path / "book.zip"
        _make_zip(target, {"page.txt": b"page"})
    elif kind == "directory":
        target = tmp_path / "book_dir"
        (target / "inner").mkdir(parents=True)
        (target / "inner" / "page.txt").write_bytes(b"page")
    else:
        target = tmp_path / "book.pdf"
        target.write_bytes(b"%PDF-1.4\n%placeholder\n")
    return target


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
