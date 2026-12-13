import argparse

lazy from agent_toolkit._atk.wi import constants as _wi_constants
lazy from agent_toolkit._atk.wi import filenames as _wi_filenames

_queue_filename_completer = _wi_filenames.make_filename_completer(_wi_constants.WI_STATES)

_active_filename_completer = _wi_filenames.make_filename_completer(_wi_constants.WI_ACTIVE_STATES)

_editable_filename_completer = _wi_filenames.make_filename_completer(_wi_constants.WI_EDITABLE_STATES)

_removable_filename_completer = _wi_filenames.make_filename_completer(_wi_constants.WI_STATES)

_hold_filename_completer = _wi_filenames.make_filename_completer((_wi_constants.WI_STATE_HOLD,))

_inbox_filename_completer = _wi_filenames.make_filename_completer((_wi_constants.WI_STATE_INBOX,))

_holdable_filename_completer = _wi_filenames.make_filename_completer(
    (
        _wi_constants.WI_STATE_INBOX,
        _wi_constants.WI_STATE_PROCESSING,
        _wi_constants.WI_STATE_ADOPTED,
        _wi_constants.WI_STATE_REJECTED,
    )
)

_returnable_filename_completer = _wi_filenames.make_filename_completer(
    (_wi_constants.WI_STATE_PROCESSING, _wi_constants.WI_STATE_ADOPTED, _wi_constants.WI_STATE_REJECTED)
)

_uwi_filename_completer = _wi_filenames.make_filename_completer(_wi_constants.WI_ACTIVE_STATES, _wi_constants.WI_TYPE_UWI)


def _add_target_branch_filter_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--target-branch",
        metavar="BRANCH",
        default=None,
        help=(
            "宛先の系統（repository登録のbranchesの名前）で限定する。target_branchを持たないWIはdefault_branchの系統として扱う。"
            "`auto`は--target-repoの作業ツリーが追跡するブランチを系統とし、系統を登録しないrepositoryでは限定しない。"
        ),
    )


def _add_mq_read_sync_args(parser: argparse.ArgumentParser) -> None:
    """`atk wi`の読み取り専用サブコマンドへ同期制御オプションを登録する。"""
    sync = parser.add_mutually_exclusive_group()
    sync.add_argument(
        "--skip-pull",
        action="store_true",
        help="remote同期全体をスキップする（ログイン時など軽量参照用）。",
    )
    sync.add_argument(
        "--pull",
        action="store_true",
        help="直近の同期省略判定を上書きしてremote同期を必ず実行する。",
    )


def _add_opening_output_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--opening-output",
        metavar="PATH",
        action="append",
        help=(
            "--dry-runの冒頭抜粋を指定先に保存する。複数原稿では--body-fileと同じ件数・順序で反復指定する。"
            "標準出力と警告の保存先（「出力保存先:」）は変えない。"
            "省略時は「出力保存先:」と同じディレクトリに、単一原稿ではdraft-opening.md、"
            "複数原稿では--body-fileの入力順に1から数えたdraft-opening-<番号>.mdとして保存する。"
        ),
    )
