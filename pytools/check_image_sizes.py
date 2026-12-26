# PYTHON_ARGCOMPLETE_OK

import argparse
import logging
import pathlib
import sys

lazy import numpy as np
lazy import tqdm

from pytools._internal import file_ops
from pytools._internal.cli import enable_completion, setup_logging
lazy from pytools.imageconverter import open_image_with_exif

logger = logging.getLogger(__name__)

_BINS = 20
_HEIGHT = 20


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("target_dir", type=pathlib.Path)
    enable_completion(parser)
    args = parser.parse_args()
    setup_logging(verbose=True)
    sys.exit(_do_dir(args.target_dir))


def _do_dir(target_dir: pathlib.Path) -> int:
    width_list = []
    height_list = []
    failures = file_ops.Failures()
    files = file_ops.scan_files(target_dir, failures, "*", recursive=True)
    for file in tqdm.tqdm(files, ascii=True, ncols=100):
        try:
            img, _ = open_image_with_exif(file)
            with img:
                width_list.append(img.width)
                height_list.append(img.height)
                with tqdm.tqdm.external_write_mode():
                    logger.info(f"{file.relative_to(target_dir)}: width={img.width} height={img.height}")
        except Exception as exc:  # noqa: BLE001  # 読めない画像は記録して集計から除外する
            logger.info(
                f"{file.relative_to(target_dir)}: skip ({exc})。"
                f"画像として読み込めないため集計から除外しました。"
                f"対応不要（処理は継続した）。"
            )

    if not width_list:
        if not failures.count:
            print(f"画像がありません: {target_dir}。画像のあるディレクトリを指定してください。", file=sys.stderr)
        return 1
    width_list = np.array(width_list)
    height_list = np.array(height_list)
    _print_histogram(width_list, "width")
    _print_histogram(height_list, "height")

    sizes = np.sqrt(width_list * height_list)
    _print_histogram(sizes, "sqrt(width * height)")
    return 1 if failures.count else 0


def _print_histogram(values: np.ndarray, title: str) -> None:
    counts, _ = np.histogram(values, bins=_BINS)
    top = int(counts.max())
    lines = min(top, _HEIGHT)
    label_width = len(str(top))
    print(f"\n{title}\n")
    for line in range(lines, 0, -1):
        level = 1 + top * (line - 1) // lines
        print(f"{level:>{label_width}}| {''.join('o' if count >= level else ' ' for count in counts)}".rstrip())
    print(f"{'':>{label_width}}  {'-' * _BINS}")
    print(f"observations: {len(values)}")
    print(f"min value: {values.min():f}")
    print(f"mean: {values.mean():f}")
    print(f"max value: {values.max():f}")


if __name__ == "__main__":
    main()
