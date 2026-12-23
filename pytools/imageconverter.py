# PYTHON_ARGCOMPLETE_OK

import argparse
import contextlib
import dataclasses
import glob
import logging
import pathlib
import secrets
import sys
import typing
import warnings

lazy import natsort
lazy import numpy as np
lazy import PIL.Image
lazy import PIL.ImageFile
lazy import PIL.ImageOps
lazy import tqdm

from pytools._internal.cli import enable_completion

logger = logging.getLogger(__name__)

_IGNORE_SUFFIXES = {".db", ".txt", ".htm", ".html", ".pdf", ".bat"}
_IMAGE_SUFFIXES = {".avif", ".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}
_TYPE_SUFFIXES = {"jpeg": ".jpg", "png": ".png", "webp": ".webp"}
_WILDCARD_CHARS = ("*", "?", "[")

_NON_JPEG_TARGET_MODES = frozenset({"L", "LA", "RGB", "RGBA"})
"""PNGとWebPの出力でメタデータ除去の往復へ渡すモード。

`np.asarray`と`PIL.Image.fromarray`の往復でモードが変わらず、どちらの形式も保存できる。
"""

_LUMINANCE_MODES = frozenset({"1", "L", "LA", "La", "I", "I;16", "F"})
"""単一の輝度チャンネルで画素を表す画像モード。透過情報の有無に応じて`L`と`LA`へ変換する。"""

OutputType = typing.Literal["jpeg", "png", "webp"]
EventSeverity = typing.Literal["warning", "error"]
ConvertEvent = tuple[pathlib.Path, EventSeverity, str]


@dataclasses.dataclass
class ConvertSummary:
    events: list[ConvertEvent]
    success_count: int


def open_image_with_exif(path: pathlib.Path) -> tuple[PIL.Image.Image, bool]:
    """EXIF情報に従い回転補正した画像と寛容モードフラグを返す。

    Pillow 12.xはPNG補助チャンク（tEXtなど）のCRCが不整合だと、`LOAD_TRUNCATED_IMAGES`が初期値の`False`のとき
    `UnidentifiedImageError`を送出して`Image.open`が失敗するが、ImageMagickなどの他ツールでは警告レベルで読み込めるケースがある。
    まず通常モード（`LOAD_TRUNCATED_IMAGES = False`）で`PIL.Image.open`を試み、
    シグネチャ判定または本体読み込みで失敗した場合のみ
    `PIL.ImageFile.LOAD_TRUNCATED_IMAGES = True`へ切り替えて再試行する。再試行で成功した場合は
    第2戻り値を`True`として返す。

    `PIL.ImageOps.exif_transpose`が例外を送出した場合は元画像のコピーへフォールバックする。

    Raises:
        PIL.UnidentifiedImageError: `Image.open`段階で発生し、寛容モードでも回復しなかった場合に伝播する。
            「非画像」を示す。
        OSError: `Image.open`または`img.load`段階で発生し、寛容モードでも回復しなかった場合に元の例外型のまま伝播する。
            シグネチャ判定は通過したが本体読み込みに失敗したことを示す。
        SyntaxError: `img.load`段階で発生し、寛容モードでも回復しなかった場合に同様に伝播する。

    Returns:
        `(image, used_truncated_fallback)`のタプル。第2要素が`True`のとき、
        Pillowが通常モードで読み込みに失敗し寛容モードへフォールバックしたことを示す。
    """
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
            except OSError, SyntaxError:
                images.close()
                used_fallback = True
        if used_fallback:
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


@contextlib.contextmanager
def _truncated_images_enabled() -> typing.Generator[None]:
    """`PIL.ImageFile.LOAD_TRUNCATED_IMAGES` を True にして実行するコンテキスト。"""
    prev = PIL.ImageFile.LOAD_TRUNCATED_IMAGES

    PIL.ImageFile.LOAD_TRUNCATED_IMAGES = True  # ty: ignore[invalid-assignment]
    try:
        yield
    finally:
        PIL.ImageFile.LOAD_TRUNCATED_IMAGES = prev


def main() -> None:
    parser = argparse.ArgumentParser(description="画像変換")
    parser.add_argument("--output-type", default="jpeg", choices=("jpeg", "png", "webp"), nargs="?")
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
    for target in args.targets:
        expanded = _expand_target(target)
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
    exit_code = 1 if (has_error or summary.success_count == 0) else 0
    sys.exit(exit_code)


def _expand_target(target: str) -> list[pathlib.Path]:
    if any(c in target for c in _WILDCARD_CHARS):
        # Windowsの`cmd`は`*`を展開しないため、Linuxシェル相当の展開をPython側で行う。
        # `**`を書けば再帰、`*`なら非再帰の挙動になる。
        results: list[pathlib.Path] = []
        for raw in glob.glob(target, recursive=True):
            path = pathlib.Path(raw)
            # `*`の非再帰仕様を保つため、ワイルドカード由来のディレクトリは再帰展開しない。
            if path.is_file():
                results.append(path)
        return results

    path = pathlib.Path(target)
    if path.is_file():
        return [path]
    if path.is_dir():
        return [child for child in path.glob("**/*") if child.is_file()]
    return []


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
    """ディレクトリまたは単一ファイルの画像を変換する。

    ディレクトリを渡した場合は配下を再帰探索する。ファイルを渡した場合はその1件を処理する。
    `_IGNORE_SUFFIXES`に該当する拡張子はスキップする。

    Args:
        target_path: 処理対象のディレクトリまたはファイル。
        output_type: 出力形式。
        max_width: 出力最大幅（これを超える場合は縮小する）。
        max_height: 出力最大高さ（これを超える場合は縮小する）。
        jpeg_quality: JPEG出力時の品質。
        repack_png: PNG入力時にwandで再パックしてメタデータを除去する。
        remove_failed: 変換に失敗したファイルを削除する。
        progress: 呼び元で作成済みのtqdm。未指定なら内部で作成する。
        log_root: 進捗ログのパス表示で起点にするディレクトリ。指定時はPOSIX区切りの
            相対パスで表示する。未指定時は絶対パスのまま表示する。

    Returns:
        画像変換の集計結果（`ConvertSummary`）。`events`は警告・失敗イベント一覧、
        `success_count`は変換成功（warning含む）数。
    """
    if target_path.is_file():
        candidates: list[pathlib.Path] = [target_path]
    else:
        candidates = [p for p in target_path.glob("**/*") if p.is_file()]
    paths = [p for p in candidates if p.suffix.lower() not in _IGNORE_SUFFIXES]
    return convert_paths(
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


def _normalize_mode(img: PIL.Image.Image, output_type: OutputType) -> PIL.Image.Image:
    """メタデータ除去の往復で保たれ、出力形式が保存できるモードへ変換した画像を返す。  pyfltr: allow-comment

    メタデータの除去は画素を`numpy`配列へコピーしてから画像を組み直す。`PIL.Image.fromarray`は
    配列の形状と要素型だけからモードを推定するため、往復の入力を推定結果が元と一致する
    モードへ限定する。限定しないと、`CMYK`はJPEGが保存できない`RGBA`として再構成され、
    パレット画像は索引値を輝度とする`L`になって色を失う。

    JPEGはアルファチャンネルと4チャンネルの色空間を保存しないため、輝度だけを持つ入力を`L`へ、
    それ以外を`RGB`へ変換する。PNGとWebPでは`_NON_JPEG_TARGET_MODES`へ限定し、透過情報を持つ入力を
    `LA`または`RGBA`へ、持たない入力を`L`または`RGB`へ変換する。
    16bitの`I;16`と1bitの`1`もこの集合の外にあるため、この変換で8bitの`L`になる。
    """
    if output_type == "jpeg":
        target = "L" if img.mode in _LUMINANCE_MODES else "RGB"
    elif img.mode in _NON_JPEG_TARGET_MODES:
        target = img.mode
    elif img.has_transparency_data:
        target = "LA" if img.mode in _LUMINANCE_MODES else "RGBA"
    else:
        target = "L" if img.mode in _LUMINANCE_MODES else "RGB"
    return img if img.mode == target else img.convert(target)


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
    """1ファイル分の変換処理。  pyfltr: allow-comment

    Returns:
        `(event, ok)`のタプル。`ok`は処理成功（warning含む）を示す。
        - 変換成功時: `(None, True)`、寛容モードフォールバック時は`(warning_event, True)`
        - 非画像と判定されてスキップした場合: `(None, False)`、拡張子が画像のものなら`(warning_event, False)`
        - 画像認識後の変換失敗時: `(error_event, False)`
    """
    save_path = path.with_suffix(suffix)
    temp_path = path.parent / f"{secrets.token_urlsafe(8)}{suffix}"
    temp_png_path = path.parent / f"{secrets.token_urlsafe(8)}.png"
    repacking = False
    try:
        # 大文字小文字を区別しない環境では、拡張子の表記だけが違う出力先は変換元自身を指す。  pyfltr: allow-comment
        in_place = save_path.exists() and save_path.samefile(path)
        if repack_png and path.suffix.lower() == ".png":
            repacking = True
            _repack_png(path, temp_png_path)
            temp_png_path.replace(path)
            repacking = False

        try:
            img, used_fallback = open_image_with_exif(path)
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
        with contextlib.ExitStack() as images:
            images.enter_context(img)
            if save_path.exists() and not in_place:
                message = (
                    f"変換後の名前の{save_path.name}が既にあるため変換していない。"
                    "両方を保持します。"
                    "変換が必要ならどちらかの名前を変えて再実行してください。"
                )
                tqdm.tqdm.write(f"{_format_log_path(path, log_root)}: warning ({message})")
                return (path, "warning", message), False
            normalized = _normalize_mode(img, output_type)
            if normalized is not img:
                images.enter_context(normalized)
            img = normalized
            if img.width >= max_width or img.height >= max_height:
                r = min(max_width / img.width, max_height / img.height)
                size = int(img.width * r), int(img.height * r)
                img = images.enter_context(img.resize(size, resample=PIL.Image.Resampling.LANCZOS))

            with PIL.Image.fromarray(np.asarray(img)) as img2:
                if output_type == "jpeg":
                    img2.save(temp_path, format="JPEG", quality=jpeg_quality)
                else:
                    img2.save(temp_path)
    except Exception as e:  # noqa: BLE001  # 変換失敗を記録して失敗件数へ数える
        temp_path.unlink(missing_ok=True)
        temp_png_path.unlink(missing_ok=True)
        # 権限や空き容量などの失敗は画像の破損ではないため、`remove_failed`でも原本を残す。  pyfltr: allow-comment
        if not _is_corrupt_png(e) if repacking else isinstance(e, OSError) and e.errno is not None:
            remove_failed = False
        # Pillowが画像と認識したファイルのみ変換失敗扱いで`remove_failed`に従って削除する。
        disposition = ("原本を削除します。バックアップから復元してください。") if remove_failed else "原本を保持します。"
        message = (
            f"convert failed ({e})。"
            f"{disposition}画像と保存先の権限を確認し、原本を保持するにはpy-imageconverter "
            f"--no-remove-failedで再実行してください。"
        )
        tqdm.tqdm.write(f"{_format_log_path(path, log_root)}: {message}")
        if remove_failed:
            path.unlink()
        return (path, "error", message), False

    temp_path.replace(save_path)
    if not in_place:
        path.unlink()
    tqdm.tqdm.write(_format_log_path(save_path, log_root))
    if used_fallback:
        message = (
            "LOAD_TRUNCATED_IMAGES フォールバックで読み込んだ。"
            "変換は完了しました。"
            "出力画像を開いて欠損を確認し、欠損があればバックアップから原本を再取得してください。"
        )
        tqdm.tqdm.write(f"{_format_log_path(save_path, log_root)}: warning ({message})")
        return (save_path, "warning", message), True
    return None, True


def _format_log_path(path: pathlib.Path, log_root: pathlib.Path | None) -> str:
    """進捗ログのパス表示を整形する。

    ``log_root`` が指定され、かつ ``path`` がその配下にある場合のみPOSIX区切りの
    相対パスへ変換する。それ以外は絶対パス文字列をそのまま返す。
    """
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


def _is_corrupt_png(error: Exception) -> bool:
    """`_repack_png`の失敗が、入力したPNGの破損によるかを判定する。  pyfltr: allow-comment

    途中で切れたPNGなど、ImageMagickが理由を示さず読取に失敗した時は、wandが`WandRuntimeError`を送る。
    """
    import wand.exceptions

    return isinstance(
        error,
        (
            wand.exceptions.CorruptImageError,
            wand.exceptions.CorruptImageFatalError,
            wand.exceptions.CoderError,
            wand.exceptions.CoderFatalError,
            wand.exceptions.WandRuntimeError,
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
                # 書き込みの失敗も破損と同じ`CoderError`で届くため、読めた後の失敗は別の型にする。  pyfltr: allow-comment
                raise OSError(str(error)) from error


if __name__ == "__main__":
    main()
