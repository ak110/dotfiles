# PYTHON_ARGCOMPLETE_OK

import argparse
import pathlib
import re
import shutil
import sys

from pytools._internal import common, file_ops
from pytools._internal.cli import enable_completion


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("-i", "--ignore-case", action="store_true")
    parser.add_argument("-d", "--dry-run", action="store_true")
    parser.add_argument("patterns", nargs="*", type=str)
    parser.add_argument("target", type=pathlib.Path)
    g = parser.add_mutually_exclusive_group()
    g.add_argument("--name", action="store_true", help="ディレクトリ名だけを照合する (default)")
    g.add_argument("--fullpath", action="store_true", help="パス全体を照合する")
    enable_completion(parser)
    args = parser.parse_args()

    if not args.target.is_dir():
        print(
            f"対象ディレクトリが存在しません: {args.target}。存在するディレクトリを指定して再実行してください。",
            file=sys.stderr,
        )
        sys.exit(1)

    flags = 0
    if args.ignore_case:
        flags |= re.IGNORECASE
    regex_list = [re.compile(pattern, flags=flags) for pattern in args.patterns]

    failures = file_ops.Failures()
    entries = file_ops.scan(args.target, failures)
    unreadable = {path for path, _ in failures.details}
    for path in entries:
        if path in unreadable or common.is_link_like(path) or not path.is_dir():
            continue
        try:
            if args.fullpath:
                if not _match(regex_list, str(path)):
                    continue
            else:
                if not _match(regex_list, path.name):
                    continue
            print(f"{path}")
            if not args.dry_run:
                shutil.rmtree(path)
        except Exception as e:  # noqa: BLE001  # 削除失敗を数え、終了コードへ変換する
            failures.count += 1
            print(
                f"{path}: rmtree failed ({e})。"
                f"後続の処理は続行します。"
                f"残った内容と削除権限・使用中のアプリを確認して再実行してください。"
            )
    sys.exit(1 if failures.count else 0)


def _match(regex_list: list[re.Pattern], value: str) -> bool:
    return any(regex.search(value) for regex in regex_list)


if __name__ == "__main__":
    main()
