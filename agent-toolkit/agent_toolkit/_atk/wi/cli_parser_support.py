import argparse
import math
import re

lazy from agent_toolkit._atk import cli_support as _cli_support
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


def _cooldown_days(value: str) -> int:
    try:
        days = int(value)
    except ValueError as error:
        raise _cli_support.argument_type_error(f"整数ではない: {value}", "3以上の整数を指定する") from error
    if days < 3:
        raise _cli_support.argument_type_error(f"3未満の値: {value}", "3以上の整数を指定する")
    return days


def _nonnegative_finite_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise _cli_support.argument_type_error(f"数値ではない: {value}", "0以上の有限な数値を指定する") from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise _cli_support.argument_type_error(f"0以上の有限な数値ではない: {value}", "0以上の有限な数値を指定する")
    return parsed


def _worktree_name(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value) is None or ".." in value:
        raise _cli_support.argument_type_error(
            f"worktree名として使えない: {value}",
            "worktree名は英数字で始め、英数字・`.`・`_`・`-`だけで指定し、`..`を含めない",
        )
    return value


def _add_important_filter_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--important",
        choices=("all", "yes", "no"),
        default="all",
        help="重要フラグで限定する。yesは重要項目、noは非重要項目、allと省略時は全項目を対象とする。",
    )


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
