import errno
import io
import pathlib
import struct
import sys
import types
import typing
import unittest.mock
import warnings
import zlib

import PIL.Image
import PIL.ImageCms
import PIL.ImageFile
import PIL.PngImagePlugin
import pytest
import wand.exceptions

from pytools import imageconverter
from pytools._internal.repack_archive_test_helpers import _cgbi_png_bytes


def _make_png(path: pathlib.Path, size: tuple[int, int] = (100, 100)) -> None:
    PIL.Image.new("RGB", size, color=(255, 0, 0)).save(path, format="PNG")


def _make_corrupt_text_png(path: pathlib.Path) -> None:
    buf = io.BytesIO()
    PIL.Image.new("RGB", (50, 50), color=(0, 255, 0)).save(buf, format="PNG")
    data = buf.getvalue()
    pos = 8
    while pos < len(data):
        chunk_len = int.from_bytes(data[pos : pos + 4], "big")
        chunk_type = data[pos + 4 : pos + 8]
        if chunk_type == b"IHDR":
            after_ihdr = pos + 8 + chunk_len + 4
            text_data = b"Comment\x00broken"
            corrupt_chunk = struct.pack(">I", len(text_data)) + b"tEXt" + text_data + b"\x00\x00\x00\x00"
            path.write_bytes(data[:after_ihdr] + corrupt_chunk + data[after_ihdr:])
            return
        pos += 8 + chunk_len + 4
    raise AssertionError("IHDR が見つからない")


def _argv(*targets: str) -> list[str]:
    return ["py-imageconverter", *targets]


def test_open_image_with_exif_normal(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "test.png"
    _make_png(path, size=(80, 60))
    img, used_fallback = imageconverter.open_image_with_exif(path)
    assert img.width == 80
    assert img.height == 60
    assert used_fallback is False


def test_open_image_with_exif_fallback_on_exif_error(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "test.png"
    _make_png(path, size=(40, 30))
    with (
        unittest.mock.patch(
            "pytools.imageconverter.PIL.ImageOps.exif_transpose",
            side_effect=Exception("exif error"),
        ),
        warnings.catch_warnings(record=True) as caught,
    ):
        warnings.simplefilter("always")
        img, used_fallback = imageconverter.open_image_with_exif(path)
    assert img.width == 40
    assert img.height == 30

    assert any("exif error" in str(w.message) for w in caught)

    assert used_fallback is False


def test_open_image_with_exif_truncated_fallback(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "corrupt.png"
    _make_corrupt_text_png(path)
    PIL.ImageFile.LOAD_TRUNCATED_IMAGES = False
    with pytest.raises(PIL.UnidentifiedImageError), PIL.Image.open(path) as img:
        img.load()

    img, used_fallback = imageconverter.open_image_with_exif(path)
    assert used_fallback is True
    assert img.width == 50
    assert img.height == 50

    assert PIL.ImageFile.LOAD_TRUNCATED_IMAGES is False


def test_open_image_with_exif_unidentified_propagates(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "not_image.bin"
    path.write_bytes(b"random binary blob")
    with pytest.raises(PIL.UnidentifiedImageError):
        imageconverter.open_image_with_exif(path)


@pytest.mark.parametrize("interrupt_retry", [False, True])
def test_open_image_closes_failed_load_before_retry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, interrupt_retry: bool
) -> None:
    path = tmp_path / "retry.png"
    _make_png(path)
    real_open = PIL.Image.open
    opened: list[PIL.Image.Image] = []

    def open_image(*args, **kwargs):
        if opened:
            assert getattr(opened[0], "fp", None) is None
        image = real_open(*args, **kwargs)
        request.addfinalizer(image.close)
        opened.append(image)
        if len(opened) == 1:

            def fail_load():
                raise OSError("本体の読取失敗")

            monkeypatch.setattr(image, "load", fail_load)
        elif interrupt_retry:

            def interrupt_load():
                raise KeyboardInterrupt

            monkeypatch.setattr(image, "load", interrupt_load)
        return image

    monkeypatch.setattr(PIL.Image, "open", open_image)
    if interrupt_retry:
        with pytest.raises(KeyboardInterrupt):
            imageconverter.open_image_with_exif(path)
    else:
        result, fallback = imageconverter.open_image_with_exif(path)
        with result:
            assert fallback and result.size == (100, 100)
    assert len(opened) == 2
    assert all(getattr(image, "fp", None) is None for image in opened)


def test_convert_directory_to_jpeg(tmp_path: pathlib.Path) -> None:
    _make_png(tmp_path / "a.png")
    _make_png(tmp_path / "b.png")
    result = imageconverter.convert_directory(tmp_path, output_type="jpeg", max_width=200, max_height=200)
    assert not result.events
    assert result.success_count == 2
    assert (tmp_path / "a.jpg").exists()
    assert (tmp_path / "b.jpg").exists()
    assert not (tmp_path / "a.png").exists()


def test_convert_directory_resizes_large_image(tmp_path: pathlib.Path) -> None:
    _make_png(tmp_path / "big.png", size=(40, 30))
    imageconverter.convert_directory(tmp_path, output_type="jpeg", max_width=20, max_height=15)
    out = tmp_path / "big.jpg"
    assert out.exists()
    with PIL.Image.open(out) as img:
        assert img.size == (20, 15)


def test_convert_directory_keeps_text(tmp_path: pathlib.Path) -> None:
    (tmp_path / "readme.txt").write_text("hello", encoding="utf-8")
    _make_png(tmp_path / "a.png")
    imageconverter.convert_directory(tmp_path, output_type="jpeg")
    assert (tmp_path / "readme.txt").exists()
    assert (tmp_path / "a.jpg").exists()


def test_convert_directory_keeps_bat(tmp_path: pathlib.Path) -> None:
    (tmp_path / "run.bat").write_text("echo hello", encoding="utf-8")
    _make_png(tmp_path / "a.png")
    result = imageconverter.convert_directory(tmp_path, output_type="jpeg")
    assert (tmp_path / "run.bat").exists()
    assert (tmp_path / "a.jpg").exists()
    assert result.success_count == 1


@pytest.mark.parametrize("output_type", ["jpeg", "png", "webp"])
def test_convert_directory_output_types(tmp_path: pathlib.Path, output_type: imageconverter.OutputType) -> None:
    _make_png(tmp_path / "a.png", size=(50, 50))
    imageconverter.convert_directory(tmp_path, output_type=output_type)
    suffix = {"jpeg": ".jpg", "png": ".png", "webp": ".webp"}[output_type]
    assert (tmp_path / f"a{suffix}").exists()


@pytest.mark.parametrize(
    ("name", "output_type", "remove_failed", "repack_png"),
    [
        ("a.png", "jpeg", True, False),
        ("a.png", "jpeg", False, False),
        ("a.png", "png", True, False),
        ("a", "jpeg", True, False),
        ("a.png", "jpeg", True, True),
    ],
)
def test_unreadable_cgbi_keeps_original(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    output_type: imageconverter.OutputType,
    remove_failed: bool,
    repack_png: bool,
) -> None:
    source = tmp_path / name
    original = _cgbi_png_bytes()
    source.write_bytes(original)
    monkeypatch.setattr(imageconverter, "_require_wand", lambda: None)
    monkeypatch.setattr(imageconverter, "_repack_png", lambda _source, output: _make_png(output))

    result = imageconverter.convert_directory(
        tmp_path, output_type=output_type, remove_failed=remove_failed, repack_png=repack_png
    )

    assert list(tmp_path.iterdir()) == [source]
    assert source.read_bytes() == original
    assert result.success_count == 0
    [(path, severity, message)] = result.events
    assert (path, severity) == (source, "warning")
    assert "CgBI" in message


def test_convert_directory_corrupt_text_png_is_warning(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "corrupt.png"
    _make_corrupt_text_png(src)
    result = imageconverter.convert_directory(tmp_path, output_type="jpeg", max_width=2048, max_height=1536)
    out = tmp_path / "corrupt.jpg"
    assert out.exists(), "寛容モードフォールバックで変換は成功する"
    assert not src.exists(), "元 PNG は変換後にリネーム消費される"
    assert result.success_count == 1
    assert len(result.events) == 1
    path, severity, _msg = result.events[0]
    assert path == out
    assert severity == "warning"


def test_convert_directory_unreadable_image_is_warned_and_kept(tmp_path: pathlib.Path) -> None:
    bad = tmp_path / "broken.png"
    bad.write_bytes(b"not a PNG file at all")
    _make_png(tmp_path / "good.png", size=(50, 50))
    result = imageconverter.convert_directory(tmp_path, output_type="jpeg", remove_failed=True)
    assert bad.exists()
    assert [(path, severity) for path, severity, _ in result.events] == [(bad, "warning")]
    assert result.success_count == 1


def test_convert_directory_random_bin_signature_skipped(tmp_path: pathlib.Path) -> None:
    bad = tmp_path / "data.bin"
    bad.write_bytes(b"random binary blob")
    PIL.Image.new("RGB", (1, 1)).save(tmp_path / "data.jpg")
    result = imageconverter.convert_directory(tmp_path, output_type="jpeg", remove_failed=True)
    assert bad.exists(), "非画像と判定されたファイルは削除されない"
    assert not result.events
    assert result.success_count == 1


def test_convert_directory_save_failure_is_error(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_png(tmp_path / "a.png", size=(50, 50))

    def fake_save(self: PIL.Image.Image, *args: typing.Any, **kwargs: typing.Any) -> None:
        del self, args, kwargs  # noqa
        raise OSError("forced save failure")

    monkeypatch.setattr(PIL.Image.Image, "save", fake_save)
    result = imageconverter.convert_directory(tmp_path, output_type="jpeg", remove_failed=True)
    assert (tmp_path / "a.png").exists(), "読めた画像は、保存に失敗しても削除されない"
    assert not (tmp_path / "a.jpg").exists()
    assert result.success_count == 0
    assert len(result.events) == 1
    path, severity, _msg = result.events[0]
    assert path == tmp_path / "a.png"
    assert severity == "error"


def test_convert_directory_single_file_path(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "single.png"
    _make_png(src, size=(60, 40))
    result = imageconverter.convert_directory(src, output_type="jpeg")
    assert (tmp_path / "single.jpg").exists()
    assert not src.exists()
    assert result.success_count == 1
    assert not result.events


def test_convert_directory_extensionless_png(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "noext"
    buf = io.BytesIO()
    PIL.Image.new("RGB", (40, 30), color=(0, 0, 255)).save(buf, format="PNG")
    src.write_bytes(buf.getvalue())
    result = imageconverter.convert_directory(tmp_path, output_type="jpeg")
    out = tmp_path / "noext.jpg"
    assert out.exists()
    assert not src.exists()
    assert result.success_count == 1


def test_main_recursive_glob_no_duplicate_processing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    _make_png(sub / "a.png")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", _argv("**/*"))
    with pytest.raises(SystemExit) as exc:
        imageconverter.main()
    assert exc.value.code == 0
    assert (sub / "a.jpg").exists()
    assert not (sub / "a.png").exists()


@pytest.mark.parametrize(
    ("scenario", "expected_code"),
    [
        ("zero", 1),
        ("one", 0),
        ("multiple", 0),
        ("success_and_error", 1),
    ],
)
def test_main_exit_code(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    expected_code: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", _argv("*"))

    if scenario in ("one", "multiple", "success_and_error"):
        _make_png(tmp_path / "a.png", size=(40, 30))
    if scenario in ("multiple", "success_and_error"):
        _make_png(tmp_path / "b.png", size=(40, 30))

    if scenario == "success_and_error":
        original_save = PIL.Image.Image.save
        call_count = [0]

        def selective_save(self: PIL.Image.Image, *args: typing.Any, **kwargs: typing.Any) -> None:
            call_count[0] += 1
            if call_count[0] >= 2:
                raise OSError("forced save failure")
            original_save(self, *args, **kwargs)

        monkeypatch.setattr(PIL.Image.Image, "save", selective_save)

    with pytest.raises(SystemExit) as exc:
        imageconverter.main()
    assert exc.value.code == expected_code


def _rgb_pixel(img: PIL.Image.Image) -> tuple[int, ...]:
    with img.convert("RGB") as rgb:
        pixel = rgb.getpixel((0, 0))
    assert isinstance(pixel, tuple)
    return pixel


_TARGET_MODES = ("L", "LA", "RGB", "RGBA")

_LOSSY_COLOR_TOLERANCE = 8

_UNIFORM_LUMINANCE = {"1": 1, "I": 76, "F": 76.0}

_EXPECTED_SAVED_MODES = {
    "RGB": {"jpeg": "RGB", "png": "RGB"},
    "RGBA": {"jpeg": "RGB", "png": "RGBA"},
    "L": {"jpeg": "L", "png": "L"},
    "LA": {"jpeg": "L", "png": "LA"},
    "P": {"jpeg": "RGB", "png": "RGB"},
    "CMYK": {"jpeg": "RGB", "png": "RGB"},
    "1": {"jpeg": "L", "png": "L"},
    "I": {"jpeg": "L", "png": "L"},
    "F": {"jpeg": "L", "png": "L"},
}
"""WebPはPillowが保存時にRGBまたはRGBAへ変換するため、保存後のモードが`_TARGET_MODES`へ収まることだけを契約とし、本対応
表の対象から外す。 pyfltr: allow-comment(外部制約)
"""


def _source_path(root: pathlib.Path, mode: str) -> pathlib.Path:
    if mode == "CMYK":
        return root / "source.jpg"
    if mode in {"I", "F"}:
        return root / "source.tiff"
    return root / "source.png"


def _make_source_image(path: pathlib.Path, mode: str) -> None:
    size = (16, 12)
    if mode in _UNIFORM_LUMINANCE:
        img = PIL.Image.new(mode, size, color=_UNIFORM_LUMINANCE[mode])
    else:
        base = PIL.Image.new("RGB", size, color=(255, 0, 0))
        if mode == "RGB":
            img = base
        elif mode == "P":
            img = base.convert("P", palette=PIL.Image.Palette.ADAPTIVE)
        else:
            img = base.convert(mode)
    img.save(path)


def _assert_color_preserved(actual: tuple[int, ...], expected: tuple[int, ...], tolerance: int) -> None:
    assert all(abs(a - e) <= tolerance for a, e in zip(actual, expected, strict=True)), f"{actual} != {expected}"


@pytest.mark.parametrize("source_mode", list(_EXPECTED_SAVED_MODES))
@pytest.mark.parametrize("output_type", ["jpeg", "png", "webp"])
def test_conversion_keeps_color_and_saves_within_target_modes(
    tmp_path: pathlib.Path,
    source_mode: str,
    output_type: imageconverter.OutputType,
) -> None:
    path = _source_path(tmp_path, source_mode)
    _make_source_image(path, source_mode)
    with PIL.Image.open(path) as source:
        assert source.mode == source_mode
        expected_color = (76, 76, 76) if source_mode in {"I", "F"} else _rgb_pixel(source)

    summary = imageconverter.convert_paths([path], output_type=output_type, remove_failed=False)

    assert not summary.events
    assert summary.success_count == 1
    saved_path = path.with_suffix({"jpeg": ".jpg", "png": ".png", "webp": ".webp"}[output_type])
    with PIL.Image.open(saved_path) as saved:
        if output_type == "webp":
            assert saved.mode in _TARGET_MODES
        else:
            assert saved.mode == _EXPECTED_SAVED_MODES[source_mode][output_type]
        actual_color = _rgb_pixel(saved)
    _assert_color_preserved(actual_color, expected_color, 0 if output_type == "png" else _LOSSY_COLOR_TOLERANCE)


@pytest.mark.parametrize("mode", ["I", "F"])
def test_unknown_luminance_range_keeps_original(tmp_path: pathlib.Path, mode: str) -> None:
    path = tmp_path / "source.tiff"
    PIL.Image.new(mode, (16, 16), 2000).save(path)
    original = path.read_bytes()

    summary = imageconverter.convert_paths([path])

    assert summary.success_count == 0
    assert path.read_bytes() == original
    assert not path.with_suffix(".jpg").exists()


@pytest.mark.parametrize("output_type", ["jpeg", "png", "webp"])
@pytest.mark.parametrize("mode", ["I;16", "I;16B"])
def test_full_luminance_range(tmp_path: pathlib.Path, mode: str, output_type: imageconverter.OutputType) -> None:
    path = tmp_path / ("source.png" if mode == "I;16" else "source.tiff")
    image = PIL.Image.new(mode, (64, 16))
    for x, value in enumerate((0, 2000, 32768, 65535)):
        image.paste(PIL.Image.new(mode, (16, 16), value), (16 * x, 0))
    image.save(path)
    with PIL.Image.open(path) as original:
        assert [original.getpixel((16 * x + 8, 8)) for x in range(4)] == [0, 2000, 32768, 65535]

    summary = imageconverter.convert_paths([path], output_type=output_type)

    assert not summary.events
    [saved] = tmp_path.iterdir()
    with PIL.Image.open(saved) as result:
        if output_type != "webp":
            assert result.mode == "L"
        for x, level in enumerate((0, 8, 128, 255)):
            assert result.getpixel((16 * x + 8, 8)) == pytest.approx(
                (level,) * 3 if output_type == "webp" else level, abs=0 if output_type == "png" else 3
            )


@pytest.mark.parametrize("output_type", ["jpeg", "png", "webp"])
@pytest.mark.parametrize("mode", ["RGBA", "LA"])
def test_transparency_on_white_only_for_jpeg(tmp_path: pathlib.Path, mode: str, output_type: imageconverter.OutputType) -> None:
    path = tmp_path / "source.png"
    image = PIL.Image.new(mode, (48, 16))
    for x, alpha in enumerate((0, 128, 255)):
        image.paste((0,) * (len(mode) - 1) + (alpha,), (16 * x, 0, 16 * x + 16, 16))
    image.save(path)

    summary = imageconverter.convert_paths([path], output_type=output_type)

    assert not summary.events
    [saved] = tmp_path.iterdir()
    with PIL.Image.open(saved) as result, result.convert("RGBA") as rgba:
        for x, alpha in enumerate((0, 128, 255)):
            expected = (255 - alpha,) * 3 + (255,) if output_type == "jpeg" else (0, 0, 0, alpha)
            assert rgba.getpixel((16 * x + 8, 8)) == pytest.approx(expected, abs=1)


def _keyed_png(depth: int, color_type: int, key: bytes, row: bytes) -> bytes:
    def chunk(name: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    header = struct.pack(">IIBBBBB", 32, 16, depth, color_type, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"tRNS", key)
        + chunk(b"IDAT", zlib.compress((b"\x00" + row) * 16))
        + chunk(b"IEND", b"")
    )


@pytest.mark.parametrize("output_type", ["jpeg", "png", "webp"])
@pytest.mark.parametrize(("depth", "packed"), [(1, 0xFF), (2, 0x55), (4, 0x11), (8, 0x01)])
def test_gray_png_transparency_key(
    tmp_path: pathlib.Path, output_type: imageconverter.OutputType, depth: int, packed: int
) -> None:
    source = tmp_path / "gray.png"
    row = bytes([packed]) * (2 * depth)
    source.write_bytes(_keyed_png(depth, 0, b"\x00\x01", row + bytes(len(row))))

    summary = imageconverter.convert_paths([source], output_type=output_type)

    assert summary.success_count == 1
    [saved] = tmp_path.iterdir()
    with PIL.Image.open(saved) as result, result.convert("RGBA") as rgba:
        if output_type == "jpeg":
            assert rgba.getpixel((8, 8)) == (255, 255, 255, 255)
        else:
            assert rgba.getchannel("A").getpixel((8, 8)) == 0
        assert rgba.getpixel((24, 8)) == pytest.approx((0, 0, 0, 255), abs=2)


@pytest.mark.parametrize("output_type", ["jpeg", "png", "webp"])
@pytest.mark.parametrize("key", [128, 2000])
def test_rgb_png_with_indistinguishable_key_keeps_original(
    tmp_path: pathlib.Path, output_type: imageconverter.OutputType, key: int
) -> None:
    source = tmp_path / "color.png"
    transparent = struct.pack(">H", key) * 3
    opaque = struct.pack(">H", key + 1) * 3
    original = _keyed_png(16, 2, transparent, transparent * 16 + opaque * 16)
    source.write_bytes(original)

    summary = imageconverter.convert_paths([source], output_type=output_type)

    assert summary.success_count == 0
    assert [severity for _, severity, _ in summary.events] == ["error"]
    assert list(tmp_path.iterdir()) == [source]
    assert source.read_bytes() == original


def test_transparent_key_is_matched_before_reducing_luminance(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "source.png"
    image = PIL.Image.new("I;16", (2, 1), 2000)
    image.putpixel((1, 0), 2001)
    image.save(path, transparency=2000)

    summary = imageconverter.convert_paths([path], output_type="png")

    assert not summary.events
    with PIL.Image.open(path) as result:
        assert result.getpixel((0, 0)) == (8, 0)
        assert result.getpixel((1, 0)) == (8, 255)


def _display_p3_profile() -> bytes:
    profile = bytearray(PIL.ImageCms.ImageCmsProfile(PIL.ImageCms.createProfile("sRGB")).tobytes())
    for tag, xyz in (
        (b"rXYZ", (0.515102, 0.241182, -0.001049)),
        (b"gXYZ", (0.291965, 0.692236, 0.041881)),
        (b"bXYZ", (0.157153, 0.066581, 0.784378)),
    ):
        offset = struct.unpack_from(">I", profile, profile.index(tag) + 4)[0]
        struct.pack_into(">iii", profile, offset + 8, *(round(value * 65536) for value in xyz))
    return bytes(profile)


@pytest.mark.parametrize("output_type", ["jpeg", "png", "webp"])
@pytest.mark.parametrize("source", ["source.jpg", "source.png", "alpha.png"])
def test_profile_is_applied_before_metadata_removal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: str, output_type: imageconverter.OutputType
) -> None:
    monkeypatch.setattr(imageconverter, "_require_wand", lambda: None)
    monkeypatch.setattr(imageconverter, "_repack_png", lambda _source, output: _make_png(output))
    path = tmp_path / source
    image = PIL.Image.new("RGB", (64, 32), (201, 60, 50))
    image.paste((60, 180, 70), (32, 0, 64, 32))
    if source == "alpha.png":
        image.putalpha(255)
        image.paste((0, 0, 0, 128), (0, 0, 64, 8))
    image.save(path, quality=100, icc_profile=_display_p3_profile())

    summary = imageconverter.convert_paths([path], output_type=output_type, repack_png=source.endswith(".png"))

    assert not summary.events
    [saved] = tmp_path.iterdir()
    with PIL.Image.open(saved) as result:
        assert "icc_profile" not in result.info
        with result.convert("RGB") as rgb:
            assert rgb.getpixel((16, 16)) == pytest.approx((219, 41, 39), abs=_LOSSY_COLOR_TOLERANCE)
            assert rgb.getpixel((48, 16)) == pytest.approx((0, 183, 49), abs=_LOSSY_COLOR_TOLERANCE)
        if source == "alpha.png" and output_type != "jpeg":
            assert result.getchannel("A").getpixel((16, 4)) == 128


@pytest.mark.parametrize("incomplete", [True, False])
def test_invalid_profile_keeps_original(tmp_path: pathlib.Path, incomplete: bool) -> None:
    path = tmp_path / "source.jpg"
    PIL.Image.new("RGB", (16, 16)).save(path, icc_profile=b"invalid")
    if incomplete:
        path.write_bytes(path.read_bytes().replace(b"ICC_PROFILE\x00\x01\x01", b"ICC_PROFILE\x00\x01\x02"))
    original = path.read_bytes()

    summary = imageconverter.convert_paths([path])

    assert summary.success_count == 0
    assert path.read_bytes() == original
    assert [severity for _, severity, _ in summary.events] == ["error"]


@pytest.mark.parametrize("output_type", ["jpeg", "png", "webp"])
def test_palette_transparency_is_preserved_or_composited(
    tmp_path: pathlib.Path,
    output_type: imageconverter.OutputType,
) -> None:
    path = tmp_path / "source.png"
    base = PIL.Image.new("RGB", (16, 12), color=(255, 0, 0))
    base.paste((0, 255, 0), (8, 0, 16, 12))
    palette = base.convert("P", palette=PIL.Image.Palette.ADAPTIVE, colors=2)
    palette.info["transparency"] = palette.getpixel((15, 0))
    palette.save(path)
    with PIL.Image.open(path) as source:
        assert source.has_transparency_data
        expected_color = _rgb_pixel(source)

    summary = imageconverter.convert_paths([path], output_type=output_type, remove_failed=False)

    assert not summary.events
    [saved_path] = tmp_path.iterdir()
    with PIL.Image.open(saved_path) as saved:
        if output_type == "jpeg":
            assert saved.getpixel((15, 0)) == pytest.approx((255, 255, 255), abs=_LOSSY_COLOR_TOLERANCE)
        else:
            assert saved.mode == "RGBA"
            transparent_pixel = saved.getpixel((15, 0))
            assert isinstance(transparent_pixel, tuple)
            assert transparent_pixel[3] == 0
        actual_color = _rgb_pixel(saved)
    _assert_color_preserved(actual_color, expected_color, 0 if output_type == "png" else _LOSSY_COLOR_TOLERANCE)


def test_existing_output_name_keeps_both_images(tmp_path: pathlib.Path) -> None:
    _make_png(tmp_path / "a.png")
    PIL.Image.new("RGB", (30, 30), color=(0, 0, 255)).save(tmp_path / "a.jpg")

    result = imageconverter.convert_directory(tmp_path)

    assert {path.name for path in tmp_path.iterdir()} == {"a.png", "a.jpg"}
    with PIL.Image.open(tmp_path / "a.jpg") as image:
        assert image.size == (30, 30)
    assert [(path.name, severity) for path, severity, _ in result.events] == [("a.png", "warning")]
    assert result.success_count == 1


@pytest.mark.parametrize("stage", ["open", "save"])
def test_system_failure_keeps_image(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    source = tmp_path / "a.png"
    _make_png(source)
    original = source.read_bytes()

    def fail(target: typing.Any, *args: typing.Any, **_kwargs: typing.Any) -> typing.Any:
        if stage == "save":
            pathlib.Path(args[0]).write_bytes(b"partial")
        raise OSError(errno.ENOSPC if stage == "save" else errno.EACCES, "OSの失敗", str(target))

    monkeypatch.setattr(*((PIL.Image, "open") if stage == "open" else (PIL.Image.Image, "save")), fail)
    result = imageconverter.convert_directory(tmp_path, remove_failed=True)

    assert [path.name for path in tmp_path.iterdir()] == ["a.png"]
    assert source.read_bytes() == original
    assert [severity for _, severity, _ in result.events] == ["error"]
    assert "原本を保持" in result.events[0][2]


def test_repack_png_without_imagemagick_changes_nothing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_png(tmp_path / "a.png")
    monkeypatch.setitem(sys.modules, "wand.image", None)

    with pytest.raises(RuntimeError, match="ImageMagick"):
        imageconverter.convert_directory(tmp_path, repack_png=True, remove_failed=True)

    assert [path.name for path in tmp_path.iterdir()] == ["a.png"]


@pytest.mark.parametrize(
    ("error", "kept"),
    [
        (wand.exceptions.BlobError("unable to write blob"), True),
        (wand.exceptions.FileOpenError("unable to open file"), True),
        (wand.exceptions.StreamError("stream failure"), True),
        (wand.exceptions.ResourceLimitError("cache resources exhausted"), True),
        (wand.exceptions.CacheError("no space left on device"), True),
        (wand.exceptions.WandRuntimeError("a delegate is missing"), True),
        (wand.exceptions.CorruptImageError("improper image header"), False),
        (wand.exceptions.CoderError("IDAT: CRC error"), False),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else None,
)
def test_repack_failure_removes_only_corrupt_image(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, error: Exception, kept: bool
) -> None:
    _make_png(tmp_path / "a.png")
    monkeypatch.setattr(imageconverter, "_require_wand", lambda: None)
    monkeypatch.setattr(imageconverter, "_repack_png", unittest.mock.Mock(side_effect=error))

    result = imageconverter.convert_directory(tmp_path, repack_png=True, remove_failed=True)

    assert (tmp_path / "a.png").exists() is kept
    assert [severity for _, severity, _ in result.events] == ["error"]
    assert ("原本を保持します" in result.events[0][2]) is kept


@pytest.mark.parametrize("collision", [True, False])
def test_repack_keeps_original_on_failure(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, collision: bool) -> None:
    source = tmp_path / "a.png"
    metadata = PIL.PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "original")
    PIL.Image.new("RGB", (1, 1)).save(source, pnginfo=metadata)
    if collision:
        (tmp_path / "a.jpg").write_bytes(b"existing")
    original = {path: path.read_bytes() for path in tmp_path.iterdir()}
    monkeypatch.setattr(imageconverter, "_require_wand", lambda: None)
    monkeypatch.setattr(imageconverter, "_repack_png", lambda _source, output: _make_png(output))
    monkeypatch.setattr(imageconverter, "_normalize_mode", unittest.mock.Mock(side_effect=ValueError("invalid mode")))

    result = imageconverter.convert_paths([source], repack_png=True)

    assert result.success_count == 0
    assert [severity for _, severity, _ in result.events] == ["warning" if collision else "error"]
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == original


@pytest.mark.parametrize("repack_png", [False, True])
def test_output_created_during_conversion_survives(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, repack_png: bool
) -> None:
    source = tmp_path / "a.png"
    _make_png(source)
    original = source.read_bytes()
    target = tmp_path / "a.jpg"
    monkeypatch.setattr(pathlib.Path, "hardlink_to", unittest.mock.Mock(side_effect=OSError(errno.EPERM, "links")))
    read = imageconverter.open_image_with_exif

    def read_with_collision(path: pathlib.Path) -> tuple[PIL.Image.Image, bool]:
        target.write_bytes(b"other")
        return read(path)

    monkeypatch.setattr(imageconverter, "_require_wand", lambda: None)
    monkeypatch.setattr(imageconverter, "_repack_png", lambda _source, output: _make_png(output, (1, 1)))
    monkeypatch.setattr(imageconverter, "open_image_with_exif", read_with_collision)
    result = imageconverter.convert_paths([source], repack_png=repack_png)

    assert result.success_count == 0
    assert [severity for _, severity, _ in result.events] == ["warning"]
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == {source: original, target: b"other"}


def test_save_without_hard_links(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "a.png"
    _make_png(source)
    monkeypatch.setattr(pathlib.Path, "hardlink_to", unittest.mock.Mock(side_effect=OSError(errno.EPERM, "links")))
    assert imageconverter.convert_paths([source]).success_count == 1
    assert not source.exists()
    with PIL.Image.open(tmp_path / "a.jpg") as image:
        assert image.format == "JPEG"


def test_repack_write_failure_keeps_image(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_png(tmp_path / "a.png")
    image = unittest.mock.MagicMock()
    image.__enter__.return_value.save.side_effect = wand.exceptions.CoderError("WriteBlob Failed")
    for name, module in (("image", types.SimpleNamespace(Image=lambda **_kwargs: image)), ("color", unittest.mock.MagicMock())):
        monkeypatch.setitem(sys.modules, f"wand.{name}", module)
        monkeypatch.setattr(wand, name, module, raising=False)

    result = imageconverter.convert_directory(tmp_path, repack_png=True, remove_failed=True)

    assert [path.name for path in tmp_path.iterdir()] == ["a.png"]
    assert "WriteBlob Failed" in result.events[0][2]


def test_output_type_without_value_is_a_usage_error(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "a.png"
    _make_png(source)
    monkeypatch.setattr(sys, "argv", _argv("--output-type", "--", str(source)))
    with pytest.raises(SystemExit) as exc:
        imageconverter.main()
    assert exc.value.code == 2
    assert source.exists()


@pytest.mark.parametrize(("size", "expected"), [((4096, 1), (2048, 1)), ((1, 4096), (1, 1536))])
def test_extremely_thin_image_is_converted(tmp_path: pathlib.Path, size: tuple[int, int], expected: tuple[int, int]) -> None:
    _make_png(tmp_path / "thin.png", size=size)

    result = imageconverter.convert_directory(tmp_path)

    assert not result.events
    assert result.success_count == 1
    with PIL.Image.open(tmp_path / "thin.jpg") as image:
        assert image.size == expected


def _truncated(path: pathlib.Path, image_format: str) -> None:
    buf = io.BytesIO()
    PIL.Image.effect_noise((64, 48), 60).save(buf, format=image_format)
    path.write_bytes(buf.getvalue()[:40] if image_format == "PNG" else buf.getvalue()[:100])


@pytest.mark.parametrize("remove_failed", [True, False])
@pytest.mark.parametrize(("name", "image_format"), [("a.png", "PNG"), ("a.jpg", "JPEG")])
def test_corrupt_image_is_removed_unless_told_to_keep(
    tmp_path: pathlib.Path, name: str, image_format: str, remove_failed: bool
) -> None:
    source = tmp_path / name
    _truncated(source, image_format)

    result = imageconverter.convert_directory(tmp_path, remove_failed=remove_failed)

    assert [path.name for path in tmp_path.iterdir()] == ([] if remove_failed else [name])
    assert [(path, severity) for path, severity, _ in result.events] == [(source, "error")]


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("data.h5", b"\x89HDF\r\n\x1a\n" + bytes(64)),
        ("data.grib", b"GRIB" + bytes(3) + b"\x01" + bytes(64)),
        ("data.bufr", b"BUFR" + bytes(64)),
    ],
    ids=["hdf5", "grib", "bufr"],
)
def test_format_without_a_reader_is_kept_with_the_reason(tmp_path: pathlib.Path, name: str, content: bytes) -> None:
    source = tmp_path / name
    source.write_bytes(content)

    result = imageconverter.convert_directory(tmp_path, remove_failed=True)

    assert source.read_bytes() == content
    [(path, severity, message)] = result.events
    assert (path, severity) == (source, "warning")
    assert "cannot find loader" in message
    assert "原本を保持します" in message


def test_eps_without_ghostscript_is_kept(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "a.eps"
    PIL.Image.new("RGB", (8, 8)).save(source, format="EPS")
    monkeypatch.setattr("PIL.EpsImagePlugin.gs_binary", False)
    monkeypatch.setattr("PIL.EpsImagePlugin.gs_windows_binary", False)

    result = imageconverter.convert_directory(tmp_path, remove_failed=True)

    assert source.exists()
    assert ["Ghostscript" in message for _, _, message in result.events] == [True]


def test_image_over_the_pixel_limit_is_kept(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "a.png"
    _make_png(source)
    monkeypatch.setattr(PIL.Image, "MAX_IMAGE_PIXELS", 100)

    result = imageconverter.convert_directory(tmp_path, remove_failed=True)

    assert source.exists()
    assert [severity for _, severity, _ in result.events] == ["warning"]


@pytest.mark.parametrize("error", [MemoryError(), OSError("out of memory when reading image file")], ids=["python", "decoder"])
def test_memory_shortage_while_reading_keeps_image(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    source = tmp_path / "a.png"
    _make_png(source)
    original, load = source.read_bytes(), PIL.ImageFile.ImageFile.load

    def fail_unless_truncation_is_allowed(image: PIL.ImageFile.ImageFile) -> typing.Any:
        if not PIL.ImageFile.LOAD_TRUNCATED_IMAGES:
            raise error
        return load(image)

    monkeypatch.setattr(PIL.ImageFile.ImageFile, "load", fail_unless_truncation_is_allowed)

    result = imageconverter.convert_directory(tmp_path, remove_failed=True)

    assert [path.name for path in tmp_path.iterdir()] == ["a.png"]
    assert source.read_bytes() == original
    assert result.success_count == 0


def _save_frames(path: pathlib.Path, image_format: str) -> None:
    red, green, blue = (PIL.Image.new("RGB", (16, 12), color=color) for color in ("red", "green", "blue"))
    red.save(path, format=image_format, save_all=True, append_images=[green, blue])


@pytest.mark.parametrize(("name", "image_format"), [("a.gif", "GIF"), ("a.png", "PNG"), ("a.webp", "WEBP"), ("a.tif", "TIFF")])
def test_first_frame_is_converted_and_the_original_is_kept(tmp_path: pathlib.Path, name: str, image_format: str) -> None:
    source = tmp_path / name
    _save_frames(source, image_format)
    original = source.read_bytes()

    result = imageconverter.convert_directory(tmp_path)

    assert {path.name for path in tmp_path.iterdir()} == {name, "a.jpg"}
    assert source.read_bytes() == original
    with PIL.Image.open(tmp_path / "a.jpg") as image:
        _assert_color_preserved(_rgb_pixel(image), (255, 0, 0), _LOSSY_COLOR_TOLERANCE)
    assert result.success_count == 1
    [(_, severity, message)] = result.events
    assert severity == "warning"
    assert name in message


@pytest.mark.parametrize("repack_png", [False, True])
def test_frames_are_kept_when_the_result_has_the_same_name(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, repack_png: bool
) -> None:
    source = tmp_path / "a.png"
    _save_frames(source, "PNG")
    original = source.read_bytes()
    monkeypatch.setattr(imageconverter, "_require_wand", lambda: None)

    result = imageconverter.convert_directory(tmp_path, output_type="png", repack_png=repack_png)

    assert [path.name for path in tmp_path.iterdir()] == ["a.png"]
    assert source.read_bytes() == original
    assert [(path, severity) for path, severity, _ in result.events] == [(source, "warning")]


def test_frames_are_not_repacked_before_the_first_one_is_converted(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "a.png"
    _save_frames(source, "PNG")
    original = source.read_bytes()
    monkeypatch.setattr(imageconverter, "_require_wand", lambda: None)
    monkeypatch.setattr(imageconverter, "_repack_png", lambda _source, output: _make_png(output))

    result = imageconverter.convert_directory(tmp_path, repack_png=True)

    assert {path.name for path in tmp_path.iterdir()} == {"a.png", "a.jpg"}
    assert source.read_bytes() == original
    assert [severity for _, severity, _ in result.events] == ["warning"]


def test_camera_jpeg_with_auxiliary_images_is_converted_in_place(tmp_path: pathlib.Path) -> None:
    source = tmp_path / "a.jpg"
    _save_frames(source, "MPO")

    result = imageconverter.convert_directory(tmp_path)

    assert not result.events
    assert result.success_count == 1
    with PIL.Image.open(source) as image:
        assert image.format == "JPEG"
