# PYTHON_ARGCOMPLETE_OK

import argparse
import contextlib
import hashlib
import io
import logging
import os
import pathlib
import sys

from pytools._internal import file_ops
from pytools._internal.cli import enable_completion, setup_logging

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="ファイルを MD5 ハッシュ名へリネームする")
    parser.add_argument("-r", "--recursive", action="store_true")
    parser.add_argument("-f", "--log-file", type=pathlib.Path, help="リネームログの追記先")
    parser.add_argument("-d", "--dry-run", action="store_true")
    parser.add_argument("path", type=pathlib.Path)
    parser.add_argument("pattern", nargs="?", default="*.*")
    enable_completion(parser)
    args = parser.parse_args()
    setup_logging()
    with (
        args.log_file.open("a", encoding="utf-8") if args.log_file and not args.dry_run else contextlib.nullcontext() as log_fp
    ):
        failures = rename_to_hash(
            args.path,
            pattern=args.pattern,
            recursive=args.recursive,
            dry_run=args.dry_run,
            log_fp=log_fp,
        )
    sys.exit(1 if failures else 0)


def rename_to_hash(
    path: pathlib.Path,
    *,
    pattern: str = "*.*",
    recursive: bool = False,
    dry_run: bool = False,
    log_fp: io.TextIOBase | None = None,
) -> int:
    scan_errors = file_ops.Failures()
    log_stat = os.fstat(log_fp.fileno()) if isinstance(log_fp, io.TextIOWrapper) else None
    files = file_ops.scan_files(path, scan_errors, pattern, recursive=recursive)
    failures = scan_errors.count
    for file in files:
        try:
            if log_stat is not None and os.path.samestat(file.stat(), log_stat):
                continue
            digest = _md5_of_file(file)
        except OSError as e:
            failures += 1
            logger.warning(
                (
                    "%s: 読み込み失敗 (%s)。"
                    "このファイルを保持して続行します。"
                    "読み取り権限と使用中のアプリを確認して再実行してください。"
                ),
                file,
                e,
            )
            continue
        new_name = f"{digest}{file.suffix}"
        new_path = file.with_name(new_name)
        if file.name.lower() == new_name.lower():
            continue
        try:
            if new_path.exists():
                if log_stat is not None and os.path.samestat(new_path.stat(), log_stat):
                    failures += 1
                    logger.warning("%s: 改名先はログです。別のログを指定して再実行してください。", file)
                    continue
                if file.is_symlink() and file.samefile(new_path):
                    logger.info("%s: 改名先の%sと同じファイルを指すリンクのため、両方を保持します。", file, new_name)
                    continue
                if _md5_of_file(new_path) != digest:
                    failures += 1
                    logger.warning(
                        "%s: 改名先の%sは名前と異なる内容を持つため、両方を保持して続行します。もう一度実行してください。",
                        file,
                        new_name,
                    )
                    continue
                logger.info("%s -> %s (既存を置換)", file.name, new_name)
                if not dry_run:
                    new_path.unlink()
                    file.rename(new_path)
            else:
                logger.info("%s -> %s", file.name, new_name)
                if not dry_run:
                    file.rename(new_path)
        except OSError as e:
            failures += 1
            logger.warning(
                "%s: %sへ改名できない (%s)。このファイルを保持して続行します。改名先の項目と権限を確認して再実行してください。",
                file,
                new_name,
                e,
            )
            continue
        if log_fp is not None:
            log_fp.write(f"{file}\t{new_path}\n")
    return failures


def _md5_of_file(path: pathlib.Path) -> str:
    h = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


if __name__ == "__main__":
    main()
