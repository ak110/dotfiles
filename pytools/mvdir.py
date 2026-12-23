# PYTHON_ARGCOMPLETE_OK

import argparse
import logging
import os
import pathlib
import shutil
import sys

from pytools._internal.cli import enable_completion, setup_logging

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("src_dir", type=pathlib.Path)
    parser.add_argument("dest_dir", type=pathlib.Path)
    enable_completion(parser)
    args = parser.parse_args()
    if args.dest_dir.resolve().is_relative_to(args.src_dir.resolve()):
        parser.error("dest_dirにはsrc_dirの外のディレクトリを指定してください")
    setup_logging(verbose=True)
    failures = move_dir(args.src_dir, args.dest_dir)
    sys.exit(1 if failures else 0)


def move_dir(src_dir: pathlib.Path, dest_dir: pathlib.Path) -> int:
    """配下を移動先へ統合し、移動せずに残した項目の件数を返す。  pyfltr: allow-comment"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    failures = 0
    for p in list(src_dir.iterdir()):
        target = dest_dir / p.name
        try:
            if p.is_dir() and not p.is_symlink() and not p.is_junction():
                failures += move_dir(p, target)
                continue
            if os.path.lexists(target):
                failures += 1
                logger.warning(
                    "移動先に同名の項目があるためスキップ: %s -> %s。両方を保持します。"
                    "内容を比較し、不要な方を削除してから再実行してください。",
                    p,
                    target,
                )
                continue
            shutil.move(p, target)
            logger.info(p)
        except OSError:
            failures += 1
            logger.warning(
                (
                    f"Error: {p}。"
                    f"この項目をスキップして後続項目を処理します。"
                    f"移動元と移動先の権限・使用中のアプリを確認して再実行してください。"
                ),
                exc_info=True,
            )
    if not failures:
        src_dir.rmdir()
    return failures


if __name__ == "__main__":
    main()
