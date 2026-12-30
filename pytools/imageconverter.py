# PYTHON_ARGCOMPLETE_OK

import argparse
import contextlib
import ctypes
import dataclasses
import io
import logging
import os
import pathlib
import secrets
import sys
import typing
import warnings

lazy import natsort
lazy import numpy as np
lazy import PIL.Image
lazy import PIL.ImageCms
lazy import PIL.ImageFile
lazy import PIL.ImageOps
lazy import tqdm

from pytools._internal import file_ops
from pytools._internal.cli import enable_completion

logger = logging.getLogger(__name__)

_IGNORE_SUFFIXES = {".db", ".txt", ".htm", ".html", ".pdf", ".bat"}
_IMAGE_SUFFIXES = {".avif", ".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}
_TYPE_SUFFIXES = {"jpeg": ".jpg", "png": ".png", "webp": ".webp"}
_WILDCARD_CHARS = ("*", "?", "[")

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_SIGNATURES_OF_IMAGES_READ_ONLY_BY_PILLOW = (_PNG_SIGNATURE, b"\xff\xd8\xff")
_BROKEN_DATA_MESSAGES = ("cannot load this image", "broken data stream", "unrecognized data stream contents", "buffer overrun")
_OUT_OF_MEMORY_MESSAGE = "out of memory"

_LUMINANCE_MODES = frozenset({"1", "L", "LA", "La", "I", "F"})

OutputType = typing.Literal["jpeg", "png", "webp"]
EventSeverity = typing.Literal["warning", "error"]
ConvertEvent = tuple[pathlib.Path, EventSeverity, str]


@dataclasses.dataclass
class ConvertSummary:
    events: list[ConvertEvent]
    success_count: int


def open_image_with_exif(path: pathlib.Path) -> tuple[PIL.Image.Image, bool]:
    with contextlib.ExitStack() as images:
        used_fallback = False
        img: PIL.Image.Image | None = None
        try:
            img = images.enter_context(PIL.Image.open(path))
        except PIL.UnidentifiedImageError:
            used_fallback = True
        else:
            try:
                img.load()
            except (OSError, SyntaxError) as error:
                # 破損を許す読み直しは、メモリ不足で欠けた画像も成功として返す。 pyfltr: allow-comment(外部制約)
                if str(error).startswith(_OUT_OF_MEMORY_MESSAGE):
                    raise
                images.close()
                used_fallback = True
        if used_fallback:
            if _is_cgbi_png(path):
                raise OSError("iOS用の拡張PNG（CgBI）の画素を読み取れません")
            with _truncated_images_enabled():
                img = images.enter_context(PIL.Image.open(path))
                img.load()
        assert img is not None
        try:
            result = PIL.ImageOps.exif_transpose(img)
        except Exception as e:  # noqa: BLE001  # 向き補正の失敗は警告し、補正なしの画像で続ける
            warnings.warn(f"{type(e).__name__}: {e}。画像の向きを確認し、誤っている場合は回転して保存し直す", stacklevel=2)
            result = img.copy()
        return result, used_fallback


def _is_cgbi_png(path: pathlib.Path) -> bool:
    with path.open("rb") as stream:
        header = stream.read(16)
    return header.startswith(_PNG_SIGNATURE) and header[12:16] == b"CgBI"


@contextlib.contextmanager
def _truncated_images_enabled() -> typing.Generator[None]:
    prev = PIL.ImageFile.LOAD_TRUNCATED_IMAGES

    PIL.ImageFile.LOAD_TRUNCATED_IMAGES = True  # ty: ignore[invalid-assignment]
    try:
        yield
    finally:
        PIL.ImageFile.LOAD_TRUNCATED_IMAGES = prev


def main() -> None:
    parser = argparse.ArgumentParser(description="画像変換")
    parser.add_argument("--output-type", default="jpeg", choices=("jpeg", "png", "webp"))
    parser.add_argument("--max-width", default=2048, type=int)
    parser.add_argument("--max-height", default=1536, type=int)
    parser.add_argument("--jpeg-quality", default=90, type=int)
    parser.add_argument("--repack-png", action="store_true")
    parser.add_argument("--no-remove-failed", action="store_true")
    parser.add_argument("targets", nargs="+", type=str)
    enable_completion(parser)
    args = parser.parse_args()

    seen_keys: set[pathlib.Path] = set()
    files: list[pathlib.Path] = []
    failures = file_ops.Failures()
    for target in args.targets:
        expanded = _expand_target(target, failures)
        if not expanded:
            logger.warning(
                (
                    "対象が見つからない: %s。"
                    "スキップして続行します。"
                    "変換が必要なら存在する画像のパスまたは一致するパターンを指定してください。"
                ),
                target,
            )
            continue
        for path in expanded:
            if path.suffix.lower() in _IGNORE_SUFFIXES:
                continue
            key = path.resolve()
            if key in seen_keys:
                continue
            seen_keys.add(key)
            files.append(path)

    summary = convert_paths(
        files,
        output_type=args.output_type,
        max_width=args.max_width,
        max_height=args.max_height,
        jpeg_quality=args.jpeg_quality,
        repack_png=args.repack_png,
        remove_failed=not args.no_remove_failed,
    )
    has_error = any(severity == "error" for _, severity, _ in summary.events)
    if summary.success_count == 0:
        logger.error(
            "変換成功 0 件。"
            "入力パス・画像形式と上の失敗理由を確認し、py-imageconverterを再実行してください。"
            "原本を保持するには--no-remove-failedを指定してください。"
        )
    exit_code = 1 if (failures.count or has_error or summary.success_count == 0) else 0
    sys.exit(exit_code)


def _expand_target(target: str, failures: file_ops.Failures) -> list[pathlib.Path]:
    path = pathlib.Path(target)
    for index, part in enumerate(path.parts):
        if any(c in part for c in _WILDCARD_CHARS):
            if not os.path.basename(target):
                return []
            root = pathlib.Path(*path.parts[:index])
            return file_ops.scan_files(root, failures, str(path.relative_to(root)), shell_glob=True)
    return _input_files(path, failures)


def _input_files(path: pathlib.Path, failures: file_ops.Failures) -> list[pathlib.Path]:
    if path.is_file():
        return [path]
    return file_ops.scan_files(path, failures, "*", recursive=True)


def convert_directory(
    target_path: pathlib.Path,
    *,
    output_type: OutputType = "jpeg",
    max_width: int = 2048,
    max_height: int = 1536,
    jpeg_quality: int = 90,
    repack_png: bool = False,
    remove_failed: bool = True,
    progress: tqdm.tqdm | None = None,
    log_root: pathlib.Path | None = None,
) -> ConvertSummary:
    failures = file_ops.Failures()
    candidates = _input_files(target_path, failures)
    paths = [p for p in candidates if p.suffix.lower() not in _IGNORE_SUFFIXES]
    summary = convert_paths(
        paths,
        output_type=output_type,
        max_width=max_width,
        max_height=max_height,
        jpeg_quality=jpeg_quality,
        repack_png=repack_png,
        remove_failed=remove_failed,
        progress=progress,
        log_root=log_root,
    )
    for path, reason in failures.details:
        summary.events.append((path, "error", reason))
    return summary


def convert_paths(
    paths: typing.Iterable[pathlib.Path],
    *,
    output_type: OutputType = "jpeg",
    max_width: int = 2048,
    max_height: int = 1536,
    jpeg_quality: int = 90,
    repack_png: bool = False,
    remove_failed: bool = True,
    progress: tqdm.tqdm | None = None,
    log_root: pathlib.Path | None = None,
) -> ConvertSummary:
    suffix = _TYPE_SUFFIXES[output_type]
    sorted_paths = list(natsort.natsorted(paths))
    events: list[ConvertEvent] = []
    success_count = 0
    if repack_png:
        _require_wand()
    with (
        contextlib.nullcontext(progress)
        if progress is not None
        else tqdm.tqdm(total=len(sorted_paths), desc="convert", unit="file", ascii=True, ncols=100)
    ) as pbar:
        for path in sorted_paths:
            event, ok = _convert_one(
                path,
                suffix=suffix,
                output_type=output_type,
                max_width=max_width,
                max_height=max_height,
                jpeg_quality=jpeg_quality,
                repack_png=repack_png,
                remove_failed=remove_failed,
                log_root=log_root,
            )
            if event is not None:
                events.append(event)
            if ok:
                success_count += 1
            pbar.update(1)
    return ConvertSummary(events=events, success_count=success_count)


def _normalize_mode(img: PIL.Image.Image, output_type: OutputType, path: pathlib.Path) -> PIL.Image.Image:
    """`PIL.Image.fromarray`は配列の形状と要素型だけからモードを推定するため、往復の入力を推定結果が元と一致する
    モードへ限定する。
    限定しないと、`CMYK`はJPEGが保存できない`RGBA`として再構成され、パレット画像は索引値を輝度とする`L`になっ
    て色を失う。 pyfltr: allow-comment(外部制約)
    """
    profile = img.info.get("icc_profile")
    if "icc_profile" in img.info and not profile:
        raise ValueError("画像に埋め込まれたICCプロファイルを読み取れません")
    if img.mode in {"L", "RGB"} and "transparency" in img.info:
        _match_png_key_depth(img, path)
    if img.mode.startswith("I;16"):
        values = np.asarray(img)
        gray = PIL.Image.fromarray(np.rint(values / np.float32(257)).astype(np.uint8))
        if "transparency" in img.info:
            gray.putalpha(PIL.Image.fromarray((values != img.info["transparency"]).astype(np.uint8) * 255))
        img = gray
    elif img.mode in {"I", "F"}:
        values = np.asarray(img)
        if not (values.min() >= 0 and values.max() <= 255):
            raise ValueError(f"{img.mode}の濃淡が0〜255の範囲を外れ、8ビットへの縮尺を決められません")

    target = "L" if img.mode in _LUMINANCE_MODES else "RGB"
    if img.has_transparency_data:
        target += "A"
    if img.mode != target and not (profile and img.mode in {"CMYK", "LAB"}):
        img = img.convert(target)
    if profile:
        img = _to_srgb(img, profile)
    if output_type == "jpeg" and img.mode in {"LA", "RGBA"}:
        background = PIL.Image.new("L" if img.mode == "LA" else "RGB", img.size, "white")
        background.paste(img, mask=img)
        return background
    return img


def _match_png_key_depth(img: PIL.Image.Image, path: pathlib.Path) -> None:
    # Pillowは2・4ビットの白黒と16ビットのRGBで、画素だけを8ビットへ変え、tRNSを元の精度で返す。 pyfltr: allow-comment(外部制約)
    with path.open("rb") as stream:
        header = stream.read(26)
    if not header.startswith(_PNG_SIGNATURE) or header[12:16] != b"IHDR":
        return
    depth, color_type = header[24:26]
    if color_type == 0 and depth in {2, 4}:
        img.info["transparency"] *= 255 // ((1 << depth) - 1)
    elif color_type == 2 and depth == 16:
        raise ValueError("16ビットRGBのPNGは読み込み時に下位8ビットを失うため、透明色を判別できません")


def _to_srgb(img: PIL.Image.Image, profile: bytes) -> PIL.Image.Image:
    alpha = img.getchannel("A") if img.mode in {"LA", "RGBA"} else None
    if alpha is not None:
        img = img.convert("L" if img.mode == "LA" else "RGB")
    converted = PIL.ImageCms.profileToProfile(img, io.BytesIO(profile), PIL.ImageCms.createProfile("sRGB"), outputMode="RGB")
    assert converted is not None
    if alpha is not None:
        converted.putalpha(alpha)
    return converted


def _convert_one(
    path: pathlib.Path,
    *,
    suffix: str,
    output_type: OutputType,
    max_width: int,
    max_height: int,
    jpeg_quality: int,
    repack_png: bool,
    remove_failed: bool,
    log_root: pathlib.Path | None = None,
) -> tuple[ConvertEvent | None, bool]:
    save_path = path.with_suffix(suffix)
    temp_path = path.parent / f"{secrets.token_urlsafe(8)}{suffix}"

    def collision() -> tuple[ConvertEvent, bool]:
        message = (
            f"変換後の名前の{save_path.name}が既にあるため変換していない。"
            "両方を保持します。"
            "変換が必要ならどちらかの名前を変えて再実行してください。"
        )
        tqdm.tqdm.write(f"{_format_log_path(path, log_root)}: warning ({message})")
        return (path, "warning", message), False

    source = path
    repacking = loading = False
    try:
        in_place = save_path.exists() and save_path.samefile(path)
        if not in_place and path.suffix.lower() in _IMAGE_SUFFIXES and save_path.exists():
            return collision()
        multiple, needs_color_data = _inspect_image(path)
        if multiple and in_place:
            message = (
                "複数のコマかページを持ち、変換すると1枚目以外を失うため変換していない。"
                "原本を保持します。"
                "1枚目だけの画像が必要なら、別の形式を--output-typeに指定して再実行してください。"
            )
            tqdm.tqdm.write(f"{_format_log_path(path, log_root)}: warning ({message})")
            return (path, "warning", message), False
        if repack_png and not multiple and not needs_color_data and path.suffix.lower() == ".png" and not _is_cgbi_png(path):
            repacking = True
            source = path.parent / f"{secrets.token_urlsafe(8)}.png"
            _repack_png(path, source)
            repacking = False

        loading = True
        try:
            img, used_fallback = open_image_with_exif(source)
        except PIL.UnidentifiedImageError:
            if path.suffix.lower() not in _IMAGE_SUFFIXES:
                return None, False
            message = (
                "画像として読めないため変換していない。"
                "原本を保持します。"
                "ファイルを開いて破損を確認し、壊れていれば再取得してください。"
            )
            tqdm.tqdm.write(f"{_format_log_path(path, log_root)}: warning ({message})")
            return (path, "warning", message), False
        loading = False
        with contextlib.ExitStack() as images:
            images.enter_context(img)
            normalized = _normalize_mode(img, output_type, source)
            if normalized is not img:
                images.enter_context(normalized)
            img = normalized
            if img.width >= max_width or img.height >= max_height:
                r = min(max_width / img.width, max_height / img.height)
                size = max(1, int(img.width * r)), max(1, int(img.height * r))
                img = images.enter_context(img.resize(size, resample=PIL.Image.Resampling.LANCZOS))

            with PIL.Image.fromarray(np.asarray(img)) as img2:
                if output_type == "jpeg":
                    img2.save(temp_path, format="JPEG", quality=jpeg_quality)
                else:
                    img2.save(temp_path)
        if in_place:
            temp_path.replace(save_path)
        else:
            try:
                _rename_output(temp_path, save_path)
            except FileExistsError:
                return collision()
    except Exception as e:  # noqa: BLE001  # 変換失敗を記録して失敗件数へ数える
        corrupt = _is_corrupt_png(e) if repacking else loading and source == path and _is_corrupt_image(e, path)
        remove_failed = remove_failed and corrupt
        if remove_failed:
            disposition = (
                "画像が壊れているため、原本を削除します。バックアップから復元してください。"
                "壊れた原本を残すには、py-imageconverterに--no-remove-failedを指定してください。"
            )
        elif corrupt:
            disposition = "画像が壊れています。原本を保持します。バックアップから復元するか、再取得してください。"
        else:
            disposition = (
                "画像が壊れているとは確かめられないため、原本を保持します。"
                "示した失敗の原因を確認し、直してから再実行するか、別のアプリで変換してください。"
            )
        message = f"convert failed ({type(e).__name__}: {e})。{disposition}"
        unreadable = loading and not corrupt and not (isinstance(e, OSError) and e.errno is not None)
        severity: EventSeverity = "warning" if unreadable else "error"
        tqdm.tqdm.write(f"{_format_log_path(path, log_root)}: {severity} ({message})")
        if remove_failed:
            path.unlink()
        return (path, severity, message), False
    finally:
        temp_path.unlink(missing_ok=True)
        if source != path:
            source.unlink(missing_ok=True)

    if not in_place and not multiple:
        path.unlink()
    tqdm.tqdm.write(_format_log_path(save_path, log_root))
    notes = []
    if multiple:
        notes.append(
            f"複数のコマかページを持つ画像の1枚目だけを{save_path.name}へ変換した。"
            f"原本の{path.name}を保持します。"
            "2枚目以降が不要なら原本を手動で削除してください。"
        )
    if used_fallback:
        notes.append(
            "LOAD_TRUNCATED_IMAGES フォールバックで読み込んだ。"
            "変換は完了しました。"
            "出力画像を開いて欠損を確認し、欠損があればバックアップから原本を再取得してください。"
        )
    if notes:
        message = "".join(notes)
        tqdm.tqdm.write(f"{_format_log_path(save_path, log_root)}: warning ({message})")
        return (save_path, "warning", message), True
    return None, True


def _rename_output(source: pathlib.Path, target: pathlib.Path) -> None:
    if os.name == "nt":
        source.rename(target)
        return
    at_fdcwd = -100
    rename_noreplace = 1
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), rename_noreplace):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


def _inspect_image(path: pathlib.Path) -> tuple[bool, bool]:
    for mode in (contextlib.nullcontext(), _truncated_images_enabled()):
        with mode:
            try:
                image = PIL.Image.open(path)
            except Exception:  # noqa: BLE001, S112  # 読めない理由は、変換の読み込みが判定して知らせる
                continue
            with image:
                if image.format == "MPO":
                    return False, False
                try:
                    needs_color_data = (
                        image.has_transparency_data or image.mode.startswith("I;16") or "icc_profile" in image.info
                    )
                    return getattr(image, "n_frames", 1) > 1, needs_color_data
                except Exception:  # noqa: BLE001  # 2枚目以降の有無が分からない画像は、原本を残す側に倒す
                    return True, True
    return False, False


def _format_log_path(path: pathlib.Path, log_root: pathlib.Path | None) -> str:
    if log_root is None:
        return str(path)
    try:
        return path.relative_to(log_root).as_posix()
    except ValueError:
        return str(path)


def _require_wand() -> None:
    try:
        import wand.image  # noqa: F401
    except ImportError:
        raise RuntimeError(
            "--repack-png を使用するには wand パッケージと ImageMagick のインストールが必要です。\n"
            "  pip install wand  # または uv pip install wand\n"
            "  # ImageMagick: https://imagemagick.org/script/download.php"
        ) from None


def _is_corrupt_image(error: Exception, path: pathlib.Path) -> bool:
    """Pillowは、破損と、画素数の上限・メモリ不足・部品の不足を、例外の型では分けない。
    「読めるデータがない」などの文は、PNGとJPEG以外では、対応していない圧縮方式でも出る。
    pyfltr: allow-comment(外部制約)
    """
    if isinstance(error, OSError) and error.errno is not None:
        return False
    message = str(error)
    if isinstance(error, SyntaxError) or (isinstance(error, (OSError, ValueError)) and "truncated" in message.lower()):
        return True
    with path.open("rb") as stream:
        if not stream.read(8).startswith(_SIGNATURES_OF_IMAGES_READ_ONLY_BY_PILLOW):
            return False
    return isinstance(error, UnicodeDecodeError) or (isinstance(error, OSError) and message.startswith(_BROKEN_DATA_MESSAGES))


def _is_corrupt_png(error: Exception) -> bool:
    import wand.exceptions

    return isinstance(
        error,
        (
            wand.exceptions.CorruptImageError,
            wand.exceptions.CorruptImageFatalError,
            wand.exceptions.CoderError,
            wand.exceptions.CoderFatalError,
        ),
    )


def _repack_png(input_path: pathlib.Path, output_path: pathlib.Path) -> None:
    import wand.color
    import wand.image

    with wand.image.Image(filename=str(input_path)) as img:
        assert img.options is not None
        img.options["png:exclude-chunk"] = "all"
        img.strip()
        with wand.color.Color("transparent"):
            try:
                img.save(filename=str(output_path))
            except Exception as error:
                # 書き込みの失敗も破損と同じ`CoderError`で届くため、読めた後の失敗は別の型にする。
                # pyfltr: allow-comment(外部制約)
                raise OSError(str(error)) from error


if __name__ == "__main__":
    main()
