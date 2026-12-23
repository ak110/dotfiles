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
        help=("宛先の系統（登録済みのブランチ名）で絞る。autoは、--target-repoの作業ツリーの系統を使う。"),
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
        help=("--dry-runの冒頭の抜粋の保存先（--body-fileと同じ件数・順で反復）。省略すると「出力保存先:」と同じ場所に置く。"),
    )
