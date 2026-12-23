# PYTHON_ARGCOMPLETE_OK

import argparse
import logging
import pathlib
import sys

lazy import numpy as np
lazy import tqdm
lazy from bashplotlib.histogram import plot_hist

from pytools._internal.cli import enable_completion, setup_logging
lazy from pytools.imageconverter import open_image_with_exif

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("target_dir", type=pathlib.Path)
    enable_completion(parser)
    args = parser.parse_args()
    setup_logging(verbose=True)
    _do_dir(args.target_dir)
    sys.exit(0)


def _do_dir(target_dir: pathlib.Path) -> None:
    width_list = []
    height_list = []
    files = [p for p in target_dir.glob("**/*") if p.is_file()]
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
        print(f"画像がありません: {target_dir}。画像のあるディレクトリを指定してください。", file=sys.stderr)
        sys.exit(1)
    width_list = np.array(width_list)
    height_list = np.array(height_list)
    plot_hist(width_list, title="width", bincount=20, showSummary=True)
    plot_hist(height_list, title="height", bincount=20, showSummary=True)

    sizes = np.sqrt(width_list * height_list)
    plot_hist(sizes, title="sqrt(width * height)", bincount=20, showSummary=True)


if __name__ == "__main__":
    main()
