import argparse
import pathlib
from collections.abc import Callable
from typing import Any

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import cli_support as _cli_support
lazy from agent_toolkit._atk import help_text as _atk_help
lazy from agent_toolkit._atk.wi import constants as _wi_constants
lazy from agent_toolkit._atk.wi import filenames as _wi_filenames
lazy from agent_toolkit._atk.wi import filters as _wi_filters
lazy from agent_toolkit._atk.wi import repo as _wi_repo


def _source_filter_type(value: str) -> str:
    remainder = value[1:] if value.startswith("!") else value
    if not remainder:
        raise _cli_support.argument_type_error(
            Check.MISTAKE.explain("空文字列は指定できません"), "空でない投入元識別子を指定する（例: --source=session-review）"
        )
    if value.startswith("!") and remainder in _wi_filters.SOURCE_CATEGORIES:
        raise _cli_support.argument_type_error(
            Check.MISTAKE.explain(f"`{value}`は指定できません（{remainder}は分類の予約語で否定できない）"),
            "人が直接起票した項目は--source=human、エージェントが起票した項目は--source=agentで指定する",
        )
    return value


def add_source_arg(parser: argparse.ArgumentParser, *, multiple: bool = False) -> None:
    parser.add_argument(
        "--source",
        metavar="NAME",
        type=_source_filter_type,
        action="append" if multiple else "store",
        default=None,
        help=(
            "起票元で絞る。humanは人の直接起票（sourceなし・空）、agentはエージェント起票（旧値human・userを含む非空）、"
            "allは全件。作業名は完全一致。指定したどれか（省略時は全件）から、!付きの名前をすべて除く。"
            "例: --source=agent '--source=!implement' '--source=!session-review'"
        ),
    )
    parser.set_defaults(_source_filter=True)


READ_TARGET_REPO_OPTIONS = ("--target-repo", "--repo", "--repository")


def add_all_states_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--all",
        "--all-states",
        "--all-status",
        action="store_true",
        dest="all_states",
        help="--state=allと同じ（--stateが優先）。",
    )


def add_target_repo_arg(
    parser: argparse.ArgumentParser,
    *,
    help_extra: str = "",
    multiple: bool = False,
    required: bool = False,
    allow_all: bool = False,
    resolved_by_consumer: bool = False,
    read_only: bool = False,
) -> None:
    default_note = (
        "" if required else "省略時はカレントディレクトリが属するリポジトリを対象とし、Gitの作業ツリー外では対象を限定しない。"
    )
    all_note = f"`{_wi_repo.TARGET_REPO_ALL}`を指定すると対象を限定しない。" if allow_all else ""
    parser.add_argument(
        *(READ_TARGET_REPO_OPTIONS if read_only else READ_TARGET_REPO_OPTIONS[:1]),
        metavar="REPO",
        action="append" if multiple else "store",
        default=None,
        required=required,
        help="対象リポジトリ（パス、正規化リモートURL、登録済みの短縮名のどれか）でフィルターまたは検証する。"
        + default_note
        + all_note
        + help_extra,
    )
    if read_only and allow_all:
        parser.add_argument(
            "--all-repos",
            dest="target_repo",
            action="append_const" if multiple else "store_const",
            const=_wi_repo.TARGET_REPO_ALL,
            help=f"--target-repo={_wi_repo.TARGET_REPO_ALL}と同じ。",
        )
    parser.set_defaults(
        _target_repo_multiple=multiple,
        _target_repo_allow_all=allow_all,
        _target_repo_resolved_by_consumer=resolved_by_consumer,
        target_repo_defaulted=False,
    )


def _absolute_path(option: str) -> Callable[[str], pathlib.Path]:
    def parse(raw_path: str) -> pathlib.Path:
        path = pathlib.Path(raw_path)
        if not path.is_absolute():
            raise _cli_support.argument_type_error(
                Check.MISTAKE.explain(f"{option}が絶対パスではない: {raw_path}"), f"{option}には絶対パスを指定する"
            )
        return path

    return parse


def add_note_args(parser: argparse.ArgumentParser, *, help_text: str) -> None:
    note = parser.add_mutually_exclusive_group()
    note.add_argument("--note", metavar="TEXT", default=None, help=help_text)
    note.add_argument(
        "--note-file",
        metavar="PATH",
        type=_absolute_path("--note-file"),
        default=None,
        help=(
            "メモを記載したUTF-8ファイルの絶対パス。引用符・改行・バッククォートを含む本文を"
            "シェルのエスケープを介さず渡す場合に使う。--noteとは併用できない。"
        ),
    )


def add_reply_args(parser: argparse.ArgumentParser) -> None:
    reply = parser.add_mutually_exclusive_group()
    reply.add_argument(
        "--reply",
        metavar="TEXT",
        default=None,
        help=(
            "スレッド形式のUWIを閉じる時に、ユーザーへの最後の一言をスレッドの投稿として残す。"
            "回答への答えや対応の結果は処理結果のメモ（--note）ではなくここに書く。"
            "旧形式のUWIでは使えないため、--noteに書く。"
        ),
    )
    reply.add_argument(
        "--reply-file",
        metavar="PATH",
        type=_absolute_path("--reply-file"),
        default=None,
        help="--replyの本文を記載したUTF-8ファイルの絶対パス。--replyとは併用できない。",
    )


def add_review_args(parser: argparse.ArgumentParser) -> None:
    review = parser.add_mutually_exclusive_group()
    review.add_argument(
        "--review-session",
        metavar="SESSION_ID",
        default=None,
        help=(
            "ユーザー向けUWIの送信前レビュー（`uwi-question-review`）に合格した担当のセッションID。"
            "`--review-unavailable-reason`とは併用できない。"
        ),
    )
    review.add_argument(
        "--review-unavailable-reason",
        metavar="REASON",
        default=None,
        help=("送信前レビュー担当を起動できなかった理由（空でない文字列）。`--review-session`とは併用できない。"),
    )


def add_answer_dispositions_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--answer-dispositions",
        metavar="JSON",
        help=(
            "回答済みの通常UWIをエージェントが終える時に、ファイル名ごとに反映先（artifact。AWI名だけでは断り、反映箇所と判断も1行で書く）か保存対象外の理由（reason）を指定する。"
            "スレッド形式では、読んだ最後のユーザーの投稿のID（post。`atk wi show`が示す）も添える。"
        ),
    )


def add_force_lease_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--force-lease",
        metavar="REASON",
        default=None,
        help=(
            "エージェント環境で、自分が所有しないWIを拒否する検査（所有の不一致）を警告に下げて続ける理由（空でない文字列）。"
            "所有セッションの停止・消失やコマンドの誤動作を確認したうえで手動回復する時に使う。--allとは併用できない。"
        ),
    )


def add_bulk_transition_args(parser: Any, *, action_label: str) -> None:
    parser.add_argument(
        "--all",
        action="store_true",
        help=f"--target-repoとフィルターに一致する全項目を{action_label}する。確認時は候補一覧を表示する。",
    )
    parser.add_argument(
        "--type",
        choices=("all", *_wi_constants.WI_TYPES),
        action="append",
        default=None,
        help="--allの対象種別。省略時は全種別を対象とする。",
    )
    parser.add_argument(
        "--state",
        "--status",
        dest="status",
        type=_wi_filters.parse_state_filter,
        metavar="STATE",
        action="append",
        default=None,
        help="対象状態（--all指定時はカンマ区切りまたは反復で複数指定可、省略時はactive。個別指定ではコマンドが受け付ける遷移元の状態を1つ指定する）。",
    )
    parser.add_argument(
        "--answered",
        choices=("all", "yes", "no"),
        action="append",
        default=None,
        help="--allのUWI回答状況。省略時は全ての回答状況を対象とする。",
    )
    add_source_arg(parser, multiple=True)
    parser.add_argument(
        "--yes",
        action="store_true",
        help=f"--allによる一括{action_label}の候補一覧と確認入力を省略する。",
    )
    parser.add_argument(
        "--skip-pull",
        action="store_true",
        help=(
            f"{action_label}対象の選定・確認をリモート同期せずローカル状態で行う"
            f"（{action_label}の直前は毎回同期する）。--all指定時のみ有効。"
        ),
    )


def begin_transition_parser(
    sub: Any, name: str, files: str, completer: Any, *, single: str = "個別指定"
) -> argparse.ArgumentParser:
    parser = _atk_help.add_command(sub, name, **_atk_help.HELP[f"atk wi {name}"])
    parser.add_argument(
        "filenames",
        metavar="FILENAME",
        nargs="*",
        help=f"{files}ファイル名。--allと併用せず、{single}では1個以上を指定する。",
    ).completer = completer  # type: ignore[attr-defined]
    return parser


def finish_transition_parser(parser: argparse.ArgumentParser, *, all_scope: str = "対象") -> None:
    add_target_repo_arg(
        parser,
        help_extra=f"個別指定時はfrontmatterと一致するか検証し、--all指定時は{all_scope}を限定する。",
        multiple=True,
    )
    parser.set_defaults(subparser=parser)


def add_adopt_parser(sub: Any) -> None:
    adopt = begin_transition_parser(
        sub, "adopt", "採用する", _wi_filenames.make_filename_completer(_wi_constants.WI_ACTIVE_STATES)
    )
    add_note_args(
        adopt,
        help_text="採否結果のメモ（本文末尾の`## 処理結果`節へ追記する）。--note=VALUE形式で渡すことを推奨。",
    )
    add_answer_dispositions_arg(adopt)
    add_reply_args(adopt)
    add_review_args(adopt)
    adopt.add_argument(
        "--commit",
        metavar="SHA",
        action="append",
        default=None,
        help=(
            '省略すると、対象リポジトリのgit log --grep "WI: <ファイル名>"で見つかったコミットを記録する'
            "（無ければ記録しない）。"
            "指定時はローカルworktreeとリビジョンを検証し、一意な長さの短縮OIDと件名を記録する。短縮OIDと完全OIDのどちらも受理する。"
            "指定した時も、同じgit log --grepで見つかったコミットを重複なく合わせて記録する。"
            "worktreeまたはリビジョンを解決できない場合は終了コード2で状態変更前に停止する。"
            "対象worktreeの絶対パスを--target-repoへ指定して再実行する。"
            "複数コミットは--commitを反復指定する。--commit=VALUE形式で渡すことを推奨。"
        ),
    )
    adopt.add_argument(
        "--skip-push",
        action="store_true",
        help="管理リポジトリへのプッシュを省略する。",
    )
    add_force_lease_arg(adopt)
    adopt.add_argument("--expect-revision", metavar="OID", help=argparse.SUPPRESS)
    add_bulk_transition_args(adopt, action_label="採用")
    finish_transition_parser(adopt)
