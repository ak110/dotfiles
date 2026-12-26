# PYTHON_ARGCOMPLETE_OK

import argparse
import logging
import pathlib
import sys

from pytools._internal import common, file_ops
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
    failures = file_ops.Failures()
    with failures.keep_going(src_dir):
        entries = file_ops.scan(src_dir, failures, recursive=False)
        if failures.count and not entries:
            return failures.count
        dest_dir.mkdir(parents=True, exist_ok=True)
        for p in entries:
            with failures.keep_going(p):
                if p.is_dir() and not common.is_link_like(p):
                    failures.count += move_dir(p, dest_dir / p.name)
                    continue
                file_ops.move(p, dest_dir / p.name)
                logger.info(p)
        if not failures.count:
            src_dir.rmdir()
    return failures.count


if __name__ == "__main__":
    main()
