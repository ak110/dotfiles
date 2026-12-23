# PYTHON_ARGCOMPLETE_OK
"""ディレクトリツリーの差分同期 (C# clonedir の Python 移植)。

コピー元の内容をコピー先へ複製する。オプションを指定しない場合は更新モード (コピー元が新しいものだけコピー)。
`--mirror` でコピー先の不要ファイル・ディレクトリも削除する。
"""

import argparse
import fnmatch
import logging
import pathlib
import shutil
import sys

from pytools._internal.cli import enable_completion, setup_logging

logger = logging.getLogger(__name__)


def main() -> None:
    """ディレクトリツリーを差分同期するエントリポイント。"""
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
    clone(args.src, args.dst, excludes=excludes, mirror=args.mirror, top_only=args.top_only, dry_run=args.dry_run)
    sys.exit(0)


def _load_excludes(path: pathlib.Path | None) -> list[str]:
    if path is None:
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _is_excluded(path: pathlib.Path, excludes: list[str]) -> bool:
    text = path.as_posix()
    return any(fnmatch.fnmatch(text, pattern) or pattern in text for pattern in excludes)


def clone(
    src: pathlib.Path,
    dst: pathlib.Path,
    *,
    excludes: list[str] | None = None,
    mirror: bool = False,
    top_only: bool = False,
    dry_run: bool = False,
) -> None:
    """`src` から `dst` へツリーを同期する。"""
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
    if not dst.exists():
        logger.info("mkdir: %s", dst)
        if not dry_run:
            dst.mkdir(parents=True)

    if not top_only:
        for sub in src.rglob("*"):
            if not sub.is_dir() or _is_excluded(sub, excludes):
                continue
            rel = sub.relative_to(src)
            target = dst / rel
            if not target.exists():
                logger.info("mkdir: %s", target)
                if not dry_run:
                    target.mkdir(parents=True)

    iterator = src.iterdir() if top_only else src.rglob("*")
    for sub in iterator:
        if not sub.is_file() or _is_excluded(sub, excludes):
            continue
        rel = sub.relative_to(src)
        target = dst / rel
        if not target.exists():
            logger.info("create: %s", target)
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sub, target)
            continue
        src_mtime = sub.stat().st_mtime
        dst_mtime = target.stat().st_mtime
        needs_copy = src_mtime != dst_mtime if mirror else dst_mtime < src_mtime
        if needs_copy:
            logger.info("update: %s", target)
            if not dry_run:
                shutil.copy2(sub, target)

    if not mirror:
        return
    dst_dirs = [] if top_only else [d for d in dst.rglob("*") if d.is_dir() and not _is_excluded(d, excludes)]
    dst_files = list(dst.iterdir()) if top_only else list(dst.rglob("*"))
    for sub in dst_files:
        if not sub.is_file() or _is_excluded(sub, excludes):
            continue
        rel = sub.relative_to(dst)
        src_equivalent = src / rel
        if not src_equivalent.exists():
            logger.info("delete: %s", sub)
            if not dry_run:
                sub.unlink()
    for sub in sorted(dst_dirs, key=lambda p: -len(p.parts)):
        rel = sub.relative_to(dst)
        src_equivalent = src / rel
        if not src_equivalent.exists():
            logger.info("rmdir: %s", sub)
            if not dry_run:
                shutil.rmtree(sub, ignore_errors=True)


if __name__ == "__main__":
    main()
