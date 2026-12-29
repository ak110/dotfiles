# PYTHON_ARGCOMPLETE_OK

import argparse
import fnmatch
import logging
import os
import pathlib
import sys

from pytools._internal import common, file_ops
from pytools._internal.cli import enable_completion, setup_logging

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="ディレクトリを同期する")
    parser.add_argument("src", type=pathlib.Path, help="コピー元ディレクトリ")
    parser.add_argument("dst", type=pathlib.Path, help="コピー先ディレクトリ")
    parser.add_argument(
        "--exclude",
        type=pathlib.Path,
        help="除外する名前かパスを1行に1つ書いたファイル（ワイルドカード可。名前の一部だけでは一致しない）",
    )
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
    parts = path.relative_to(root).parts
    relative = "/".join(parts)
    prefix = root.as_posix()
    for pattern in excludes:
        from_root = pattern.startswith(f"{prefix}/")
        if from_root:
            pattern = pattern.removeprefix(prefix)
        if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(f"/{relative}", pattern):
            return True
        names = [name for name in pattern.split("/") if name]
        starts = range(1 if from_root else len(parts))
        if any(_match_names(parts[start : start + len(names)], names) for start in starts):
            return True
    return False


def _match_names(parts: tuple[str, ...], names: list[str]) -> bool:
    return len(parts) == len(names) and all(
        part == name or fnmatch.fnmatch(part, name) for part, name in zip(parts, names, strict=True)
    )


# 時刻の刻みは、NTFSが100ナノ秒、exFATが10ミリ秒、FATが2秒で、ほかに1マイクロ秒と1秒のファイルシステムがある。
# pyfltr: allow-comment(外部制約)
_MTIME_UNITS_NS = (100, 1_000, 10_000_000, 1_000_000_000, 2_000_000_000)


def _is_same_mtime(source: os.stat_result, target: os.stat_result) -> bool:
    """転送先の時刻が粗い刻みに載り、差がその刻み未満で、サイズも同じなら、保存時に端数が落ちただけとみなす。
    pyfltr: allow-comment(判断の理由)
    """
    difference = abs(source.st_mtime_ns - target.st_mtime_ns)
    return difference == 0 or (
        source.st_size == target.st_size
        and any(target.st_mtime_ns % unit == 0 and difference < unit for unit in _MTIME_UNITS_NS)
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
                source_stat, target_stat = sub.stat(), target.stat()
                if _is_same_mtime(source_stat, target_stat) or (
                    not mirror and target_stat.st_mtime_ns > source_stat.st_mtime_ns
                ):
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
