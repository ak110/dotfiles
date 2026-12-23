# PYTHON_ARGCOMPLETE_OK

import argparse
import logging
import pathlib
import sys

from agent_toolkit._atk import outcome

from pytools._internal.cli import enable_completion
from pytools._internal.dirsize_report import write_report

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024


def main() -> None:
    outcome.force_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="ディレクトリサイズを集計する",
        epilog=(
            "レポートは本文を開かず、リンク・junction・reparse point・別ファイルシステムを追跡しません。"
            "ホーム直下のPictures・Photos・OneDrive・Dropbox・iCloudDrive、OneDrive系環境変数の対象と出力先を除外します。"
            "任意配置の写真・同期領域は--excludeで指定してください。未指定の通常ディレクトリは走査されます。"
            "除外・取得不能・消失はHTMLへ表示し、部分取得は終了1で前回比を計算しません。"
            "レポートを使わない集計も、リンクとjunctionを数えず、読めないディレクトリをstderrへ表示して終了1にします。"
        ),
    )
    parser.add_argument("-r", "--recursive", nargs="?", const=1, type=int, default=0, help="再帰深度 (省略時 0: 直下のみ)")
    parser.add_argument("-e", "--progress", action="store_true", help="進捗を stderr に表示する")
    parser.add_argument("-a", "--all", action="store_true", help="1 MiB 未満も表示する")
    parser.add_argument("--report-dir", type=pathlib.Path, help="メタデータだけでローカルHTML・CSV履歴を保存する出力先")
    parser.add_argument(
        "--exclude",
        action="append",
        type=pathlib.Path,
        help="レポート用除外パス (反復可、相対パスはtarget基準)。任意配置の写真・同期領域は明示指定が必要",
    )
    parser.add_argument("target", nargs="?", type=pathlib.Path, default=pathlib.Path.cwd())
    enable_completion(parser)
    args = parser.parse_args()
    if args.exclude and args.report_dir is None:
        parser.error("--exclude は --report-dir と併せて指定してください")
    if args.report_dir is not None:
        try:
            status = write_report(args.target, args.report_dir, args.exclude or [])
        except (OSError, ValueError) as exc:
            print(f"容量レポートを保存できません: {exc}。パス・除外指定・履歴・空き容量を確認してください。", file=sys.stderr)
            sys.exit(1)
        print(f"容量レポート: {args.report_dir / 'report.html'}")
        if status:
            print("部分取得です。HTMLの取得状態を確認し、アクセス可能な対象で再実行してください。", file=sys.stderr)
        sys.exit(status)
    unreadable: list[OSError] = []
    total = _dir_size(args.target, unreadable, depth=args.recursive, progress=args.progress, show_all=args.all, ply=0)
    print()
    print(f"{total // _MIB:8d}MiB\t.")
    if unreadable:
        for error in unreadable:
            print(f"読めないディレクトリ: {error}", file=sys.stderr)
        print(
            f"{len(unreadable)}件のディレクトリの容量が合計に入っていません。パスと権限を確かめて再実行してください。",
            file=sys.stderr,
        )
        sys.exit(1)
    sys.exit(0)


def _dir_size(path: pathlib.Path, unreadable: list[OSError], *, depth: int, progress: bool, show_all: bool, ply: int) -> int:
    total = 0
    subsizes: list[tuple[str, int]] = []
    if progress and ply <= 2:
        print(f"{path} 検索中 . . .", file=sys.stderr)
    blocked: OSError | None = None
    try:
        for entry in path.iterdir():
            try:
                # リンク先を数えると、同じ容量を二重に足し、循環では終わらない。  pyfltr: allow-comment
                if entry.is_symlink() or entry.is_junction():
                    continue
                if entry.is_file():
                    total += entry.stat().st_size
                elif entry.is_dir():
                    sub_total = _dir_size(entry, unreadable, depth=depth - 1, progress=progress, show_all=show_all, ply=ply + 1)
                    subsizes.append((entry.name, sub_total))
                    total += sub_total
                else:
                    entry.lstat()
            except PermissionError as error:
                blocked = error
            except OSError:
                continue
    except OSError as error:
        unreadable.append(error)
        return total
    if blocked is not None:
        unreadable.append(PermissionError(blocked.errno, blocked.strerror, str(path)))
    if subsizes and depth >= 0 and (show_all or total >= _MIB):
        subsizes.sort(key=lambda x: x[1])
        print()
        print(f"{path}:")
        for name, size in subsizes:
            print(f"{size // _MIB:8d}MiB\t{name}")
    if progress and depth >= -1:
        print(f"{path} => {total // _MIB} MiB", file=sys.stderr)
    return total


if __name__ == "__main__":
    main()
