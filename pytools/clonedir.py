# PYTHON_ARGCOMPLETE_OK

import argparse
import fnmatch
import logging
import pathlib
import sys

from pytools._internal import common, file_ops
from pytools._internal.cli import enable_completion, setup_logging

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="ディレクトリを同期する")
    parser.add_argument("src", type=pathlib.Path, help="コピー元ディレクトリ")
    parser.add_argument("dst", type=pathlib.Path, help="コピー先ディレクトリ")
    parser.add_argument("--exclude", type=pathlib.Path, help="除外パターンを改行区切りで書いたファイル")
    parser.add_argument("-m", "--mirror", action="store_true", help="コピー先の不要ファイルを削除する")
    parser.add_argument("-t", "--top-only", action="store_true", help="最上位ディレクトリのみ処理する")
    parser.add_argument("-d", "--dry-run", action="store_true")
    enable_completion(parser)
    args = parser.parse_args()
    setup_logging()
    excludes = _load_excludes(args.exclude)
    failures = clone(args.src, args.dst, excludes=excludes, mirror=args.mirror, top_only=args.top_only, dry_run=args.dry_run)
    sys.exit(1 if failures else 0)


def _load_excludes(path: pathlib.Path | None) -> list[str]:
    if path is None:
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]


def _is_excluded(path: pathlib.Path, root: pathlib.Path, excludes: list[str]) -> bool:
    relative = path.relative_to(root).as_posix()
    anchored = f"/{relative}"
    prefix = root.as_posix()
    excludes = [pattern.removeprefix(prefix) if pattern.startswith(f"{prefix}/") else pattern for pattern in excludes]
    return any(
        fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(anchored, pattern) or pattern in anchored for pattern in excludes
    )


def clone(
    src: pathlib.Path,
    dst: pathlib.Path,
    *,
    excludes: list[str] | None = None,
    mirror: bool = False,
    top_only: bool = False,
    dry_run: bool = False,
) -> int:
    excludes = excludes or []
    src = src.resolve()
    dst = dst.resolve()
    if not src.is_dir():
        raise FileNotFoundError(
            f"転送元ディレクトリが存在しません: {src}。存在するディレクトリをsrcに指定して再実行してください。"
        )
    if mirror and not top_only and dst in src.parents:
        raise ValueError(
            f"転送元が転送先の中にあるため、--mirrorでは転送元も削除されます: {src} と {dst}。"
            "転送元を含まない転送先を指定してください。"
        )
    nested_destination = src in dst.parents

    def exclude_source(path: pathlib.Path) -> bool:
        return (nested_destination and path.is_relative_to(dst)) or _is_excluded(path, src, excludes)

    failures = file_ops.Failures()
    directories: list[pathlib.Path] = []
    files: list[pathlib.Path] = []
    for sub in file_ops.scan(src, failures, recursive=not top_only, ignore=exclude_source):
        if exclude_source(sub):
            continue
        with failures.keep_going(sub):
            if file_ops.is_dir(sub):
                directories.append(sub)
            elif file_ops.is_file(sub):
                files.append(sub)
    source_is_complete = not failures.count

    if not dst.exists():
        logger.info("mkdir: %s", dst)
        if not dry_run:
            dst.mkdir(parents=True)

    conflicts: set[pathlib.Path] = set()

    def conflicted(target: pathlib.Path) -> bool:
        return not conflicts.isdisjoint((target, *target.parents))

    for sub in [] if top_only else directories:
        target = dst / sub.relative_to(src)
        with failures.keep_going(target):
            if conflicted(target) or file_ops.is_dir(target):
                continue
            if not file_ops.is_missing(target):
                conflicts.add(target)
                failures.add(target, f"転送元はディレクトリで、転送先はディレクトリではない: {sub}")
                continue
            logger.info("mkdir: %s", target)
            if not dry_run:
                target.mkdir(parents=True)

    for sub in files:
        target = dst / sub.relative_to(src)
        with failures.keep_going(target):
            if conflicted(target):
                continue
            if file_ops.is_dir(target):
                conflicts.add(target)
                failures.add(target, f"転送元はファイルで、転送先はディレクトリ: {sub}")
                continue
            if file_ops.is_file(target):
                src_mtime = sub.stat().st_mtime
                dst_mtime = target.stat().st_mtime
                needs_copy = src_mtime != dst_mtime if mirror else dst_mtime < src_mtime
                if not needs_copy:
                    continue
                logger.info("update: %s", target)
            else:
                logger.info("create: %s", target)
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                file_ops.copy_file(sub, target)

    if not mirror or not dst.exists():
        return failures.count
    if not source_is_complete:
        logger.warning(
            "転送元に読めない項目があるため、--mirrorの削除を行いません: %s。"
            "読めない項目を直すか--excludeで除いてから再実行してください。",
            src,
        )
        return failures.count

    kept: set[pathlib.Path] = set()
    for sub in reversed(file_ops.scan(dst, failures, recursive=not top_only)):
        before = failures.count
        excluded = _is_excluded(sub, dst, excludes)
        with failures.keep_going(sub):
            source = src / sub.relative_to(dst)
            if not excluded and not conflicted(sub) and file_ops.is_missing(source):
                _delete(
                    sub, in_missing_directory=file_ops.is_missing(source.parent), kept=kept, top_only=top_only, dry_run=dry_run
                )
        if excluded or failures.count > before:
            kept.update(sub.parents)
    return failures.count


def _delete(path: pathlib.Path, *, in_missing_directory: bool, kept: set[pathlib.Path], top_only: bool, dry_run: bool) -> None:
    if common.is_link_like(path) or not path.is_dir():
        if not in_missing_directory and not file_ops.is_file(path):
            return
        logger.info("delete: %s", path)
        if not dry_run:
            common.remove_link_like(path) if common.is_link_like(path) else path.unlink()
        return
    if top_only:
        return
    if path in kept:
        logger.info("除外か失敗で残した項目があるため、ディレクトリを残します: %s", path)
        return
    logger.info("rmdir: %s", path)
    if not dry_run:
        path.rmdir()


if __name__ == "__main__":
    main()
