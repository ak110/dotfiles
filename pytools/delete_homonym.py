# PYTHON_ARGCOMPLETE_OK

import argparse
import contextlib
import filecmp
import io
import logging
import pathlib
import re
import sys

from pytools._internal import file_ops
from pytools._internal.cli import enable_completion, setup_logging

logger = logging.getLogger(__name__)

_HASH_RE = re.compile(r"^([0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64})$")


def main() -> None:
    parser = argparse.ArgumentParser(description="同名ファイルの重複を削除する")
    parser.add_argument("-r", "--recursive", action="store_true")
    parser.add_argument("-n", "--no-hash-only", action="store_true", help="ハッシュ名以外も対象にする")
    parser.add_argument("-f", "--log-file", type=pathlib.Path, help="削除ログの追記先")
    parser.add_argument("-d", "--dry-run", action="store_true")
    parser.add_argument("pattern", type=str, help="検索 glob パターン (例: *.jpg)")
    parser.add_argument("paths", nargs="+", type=pathlib.Path)
    enable_completion(parser)
    args = parser.parse_args()
    setup_logging()
    with (
        args.log_file.open("a", encoding="utf-8", buffering=1)
        if args.log_file and not args.dry_run
        else contextlib.nullcontext()
    ) as log_fp:
        failures = delete_homonym(
            args.paths,
            pattern=args.pattern,
            recursive=args.recursive,
            hash_only=not args.no_hash_only,
            dry_run=args.dry_run,
            log_fp=log_fp,
        )
    sys.exit(1 if failures else 0)


def delete_homonym(
    paths: list[pathlib.Path],
    *,
    pattern: str,
    recursive: bool = False,
    hash_only: bool = True,
    dry_run: bool = False,
    log_fp: io.TextIOBase | None = None,
) -> int:
    failures = file_ops.Failures()
    log_failures = 0
    registry: dict[str, pathlib.Path] = {}
    for base in paths:
        base = base.resolve()
        logger.info("%s の処理中...", base)
        for file in file_ops.scan_files(base, failures, pattern, recursive=recursive):
            name = file.stem.lower()
            if hash_only and not _HASH_RE.match(name):
                continue
            existing = registry.get(name)
            if existing is None:
                registry[name] = file
                continue
            if file.resolve() == existing.resolve():
                continue
            with failures.keep_going(file):
                if not filecmp.cmp(existing, file, shallow=False):
                    failures.add(
                        file,
                        f"名前は同じで中身が違うため、両方を残した: {existing}。"
                        "両ファイルを開いて内容を比較し、要らない方だけを消す",
                    )
                    continue
                if existing.stat().st_mtime <= file.stat().st_mtime:
                    target, kept = file, existing
                else:
                    target, kept = existing, file
                logger.info("delete: %s by %s", target, kept)
                if not dry_run:
                    target.unlink()
                registry[name] = kept
                if not dry_run and log_fp is not None:
                    try:
                        log_fp.write(f'"{target}" by "{kept}"\n')
                    except (OSError, UnicodeError) as error:
                        log_failures += 1
                        logger.warning(
                            "%sを削除し、%sを残しました。削除ログへの記録に失敗しました（%s）。この内容を控えてください。",
                            target,
                            kept,
                            error,
                        )
    return failures.count + log_failures


if __name__ == "__main__":
    main()
