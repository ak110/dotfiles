import argparse
import pathlib
from typing import Any

from agent_toolkit._atk.wi.cli_parser_support import (
    _active_filename_completer,
    _add_opening_output_arg,
    _editable_filename_completer,
    _hold_filename_completer,
    _holdable_filename_completer,
    _inbox_filename_completer,
    _removable_filename_completer,
    _returnable_filename_completer,
)
lazy from agent_toolkit._atk import help_text as _atk_help
lazy from agent_toolkit._atk.wi import arguments as _arguments
lazy from agent_toolkit._atk.wi import cli_input as _wi_cli_input
lazy from agent_toolkit._atk.wi import constants as _wi_constants
lazy from agent_toolkit._atk.wi.mutations import unread_appends as _unread_appends

_WAITS_REFERENCE = (
    "待たせる手段と、自分の担当にする手段（着手）の効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある。"
)
_REASON_HELP = "--cooldown-untilの時刻の根拠と出所（1行）。"
_RECHECK_HELP = (
    "時刻の分からない外部の出来事を待つ。24時間ごとに候補へ戻り、本文の`## 再確認の手順`（必須）で確かめ直す。"
    "--cooldown-untilとは併用できない。"
)

_WAIT_RELEASE_HELP = (
    "PyPIかnpmの新しいバージョンの公開を待つ（反復可）。`pypi:<名前>@<確かめ終えたバージョン>`か`npm:<名前>@<確かめ終えたバージョン>`で指定する。"
    "process-loopが1日1回、公開から1日以上たった最新の安定版を読み、どれかが指定より新しくなった時だけ候補へ戻して本文に残す。"
    "本文に`## 再確認の手順`が必須で、--cooldown-until・--recheckとは併用できない。"
)


def _add_wait_release_arg(parser: Any) -> None:
    parser.add_argument("--wait-release", metavar="PACKAGE@VERSION", action="append", default=None, help=_WAIT_RELEASE_HELP)


def _add_user_instruction_arg(parser: Any, operation: str) -> None:
    parser.add_argument(
        "--user-instruction",
        action="store_true",
        help=(
            f"ユーザーが会話で明示に{operation}を指示した時だけ付ける。"
            f"エージェント環境の{operation}はこの指定が無ければ拒否する（保留はユーザーが置き、ユーザーが解く）。"
            + _WAITS_REFERENCE
        ),
    )


def _add_wi_add_parser(sub: Any) -> None:
    add = _atk_help.add_command(sub, "add", **_atk_help.HELP["atk wi add"])
    add.set_defaults(repo_path_override=None)
    add.legacy_positional = ("repo_path_override", _wi_cli_input.legacy_repo_path)
    add.add_argument(
        "--body-file",
        metavar="PATH",
        action="append",
        default=None,
        help=("本文のファイル。複数回指定すると複数件を投入する。"),
    )
    placement = add.add_mutually_exclusive_group()
    placement.add_argument(
        "--batch",
        action="store_true",
        help=(
            "`atk wi show --all`の出力をまとめて取り込む（移行・復元用）。"
            "本文とfrontmatterを保ち、対象リポジトリは各項目のfrontmatterから決める。"
        ),
    )
    placement.add_argument(
        "--draft-base",
        nargs=2,
        metavar=("BRANCH", "OID"),
        help=("原稿の調査に使ったブランチと完全OID。その後に本文が挙げるパスが変わっていれば拒否する（--dry-runでは警告）。"),
    )
    add.add_argument(
        "--batch-source-file",
        metavar="PATH",
        action="append",
        help="--batch用。照合する元原稿（複数指定可）。",
    )
    add.add_argument(
        "--batch-same",
        metavar="NAME",
        action="append",
        help=(
            "--batch用。同名の既存項目と同じものとして取り込まない名前（複数指定可）。"
            "同じ項目かを判別できずに拒否された時だけ使う。"
        ),
    )
    add.add_argument(
        "--batch-distinct",
        metavar="NAME",
        action="append",
        help=(
            "--batch用。同名の既存項目と別のものとして番号を付け直す名前（複数指定可）。"
            "同じ項目かを判別できずに拒否された時だけ使う。"
        ),
    )
    add.add_argument(
        "--force",
        action="store_true",
        help="--draft-baseの照合の拒否を警告にして保存する。",
    )
    add.add_argument(
        "--dry-run",
        action="store_true",
        help=("保存せずに検証し、冒頭の抜粋と出力の保存先を示す。--batchとは併用できない。"),
    )
    add.add_argument(
        "--type",
        choices=_wi_constants.WI_TYPES,
        default=None,
        help="種別。省略時はawi。uwiはユーザーへの質問・報告。",
    )
    add.add_argument(
        "--scope",
        metavar="NAME",
        default=None,
        help="UWIの適用範囲を表す名前。",
    )
    add.add_argument(
        "--question-type",
        metavar="{" + ",".join(_wi_constants.NEW_QUESTION_TYPES) + "}",
        default=None,
        help=(
            "UWIの形式。質問は--question-fileで渡す（省略時はchoice）。"
            "post-approvalは無承認操作の事後承認（2択）、reportは回答不要の完了報告・通知で、どちらも--body-fileで渡す。"
        ),
    )
    add.add_argument(
        "--notice",
        choices=_wi_constants.NOTICE_KINDS,
        default=None,
        help=(
            "回答を求めない通知の届け方（reportだけ。省略時はchange）。process-loopが動く場所では、now以外を1日1件にまとめて届ける。"
            "change: 使い方や見た目の変更。findings: 調べた結果など（リポジトリごとの最後に載る）。"
            "now: 放っておくと使えなくなる機能かなくなるデータがある知らせと、頼まれた作業の返事。すぐに届く。"
        ),
    )
    add.add_argument(
        "--question-file",
        metavar="PATH",
        action="append",
        default=None,
        help=(
            "質問のUWIのJSON（形は下の例）。choicesは2つ以上。"
            "判断に要る理由と、ユーザーが確かめる手順（実行できるコマンドと、各選択肢に当たる結果）はbodyに書く。"
            "複数回指定できる。"
        ),
    )
    add.add_argument(
        "--from-wi",
        action="append",
        metavar="WI",
        help="派生元のAWI・UWI名。WIごとに--from-wiを付ける。元がない時はnone。回答待ちとは別。",
    )
    add.add_argument(
        "--distinct-from",
        metavar="UWI",
        action="append",
        default=None,
        help=(
            "質問のUWI用。同じ元のAWIについて質問を続けられるUWI（質問と、発話への返事。終了済みも含む）があると登録を断る。"
            "話題が別の時と、前の質問の答えを待つと作業が止まる時だけ、そのUWI名を指定する（複数指定可）。"
        ),
    )
    add.add_argument(
        "--depends-on",
        metavar="FILENAME",
        action="append",
        default=None,
        help="先に終わるのを待つ項目（AWIだけ。複数指定可）。",
    )
    add.add_argument(
        "--cooldown-until",
        metavar="DATETIME",
        default=None,
        help=("この日時（時差付きISO 8601）まで着手させない。--cooldown-reasonと組で使い、時刻が決まっている待ちだけに使う。"),
    )
    add.add_argument("--cooldown-reason", metavar="TEXT", default=None, help=_REASON_HELP)
    add.add_argument("--recheck", action="store_true", help=_RECHECK_HELP)
    _add_wait_release_arg(add)
    add.add_argument(
        "--start-processing",
        action="store_true",
        help=(
            "保存と同時に着手し、所有を自分のセッションにする（AWIと、`--question-type=report --notice=now`のUWI）。"
            "続けないなら`atk wi return-to-inbox`で戻す。"
        ),
    )
    add.add_argument(
        "--hold",
        action="store_true",
        help=("holdへ保存し、ユーザーが解くまで着手させない。エージェントは--user-instructionも要る。"),
    )
    _add_user_instruction_arg(add, "保留")
    add.add_argument(
        "--detailed",
        "--detail",
        dest="detailed",
        action="store_true",
        help=("詳細化を終えた印を付ける。"),
    )
    add.add_argument(
        "--confirm-plan",
        dest="confirm_plan",
        action="store_true",
        help=("実装の前に方針をユーザーに確かめる印を付ける。"),
    )
    add.add_argument(
        "--source",
        metavar="NAME",
        default=None,
        help=(
            "投入元の作業かスキルの名前（例: add-awi-by-user）。"
            "ユーザーの依頼でも起票した作業名を付ける。エージェントの未指定・human・user・agentは起動元、分からなければagentになる。"
            "人の直接起票（humanも未設定に統一）とrun-skillの報告では省く。"
        ),
    )
    add.add_argument("--kind", choices=_wi_constants.WI_KINDS, help="AWIの分類。原稿のfrontmatterのkindと同じ。")
    add.add_argument("--priority", choices=_wi_constants.WI_PRIORITIES, help="AWIの優先度。原稿のfrontmatterのpriorityと同じ。")
    add.add_argument(
        "--process-wi-timing",
        choices=("this-run", "next-run"),
        help=("process-wiの単回実行だけで使う。今の実行で扱う（this-run）か、キューに残す（next-run）か。"),
    )
    _arguments.add_target_repo_arg(
        add,
        help_extra=("通常は対象の作業ツリーのパスを渡し、URLはローカルにクローンが無い時だけ使う。"),
        resolved_by_consumer=True,
    )
    add.add_argument(
        "--target-branch",
        metavar="BRANCH",
        default=None,
        help=("宛先のブランチ（登録済みの名前）。省略時は登録のdefault_branch。"),
    )
    _arguments.add_review_args(add)
    add.set_defaults(subparser=add)
    _add_opening_output_arg(add)


def _add_mq_transition_parsers(sub: Any) -> None:
    start_processing = _arguments.begin_transition_parser(
        sub, "start-processing", "処理開始するAWIまたはUWIの", _inbox_filename_completer
    )
    _arguments.add_bulk_transition_args(start_processing, action_label="処理開始")
    _add_user_instruction_arg(start_processing, "保留した項目の着手")
    _arguments.finish_transition_parser(start_processing)

    hold = _arguments.begin_transition_parser(sub, "hold", "保留する", _holdable_filename_completer)
    _add_user_instruction_arg(hold, "保留")
    _arguments.add_force_lease_arg(hold)
    _arguments.add_bulk_transition_args(hold, action_label="保留")
    hold.set_defaults(state=None)
    _arguments.finish_transition_parser(hold)

    unhold = _arguments.begin_transition_parser(sub, "unhold", "保留を解除する", _hold_filename_completer)
    _add_user_instruction_arg(unhold, "保留の解除")
    _arguments.add_bulk_transition_args(unhold, action_label="保留解除")
    _arguments.finish_transition_parser(unhold)

    return_to_inbox = _arguments.begin_transition_parser(sub, "return-to-inbox", "差し戻す", _returnable_filename_completer)
    return_to_inbox.add_argument(
        "--cooldown-until",
        metavar="DATETIME",
        default=None,
        help=(
            "既知の時刻まで再処理の対象から外す。タイムゾーン付きISO 8601日時を指定し、--cooldown-reasonとの併用が必須。"
            "--cooldown-until・--recheck・--wait-releaseをどれも省くと保存済みの待ちを変えない。空文字列で期限・根拠・再確認の回数を外す。"
            "processingのAWIへの既知の期限はeditとreturn-to-inboxを合わせて2回まで。3回目は保存せずに拒否する。"
            + _WAITS_REFERENCE
        ),
    )
    return_to_inbox.add_argument("--cooldown-reason", metavar="TEXT", default=None, help=_REASON_HELP)
    return_to_inbox.add_argument("--recheck", action="store_true", help=_RECHECK_HELP)
    _add_wait_release_arg(return_to_inbox)
    return_to_inbox.add_argument(
        "--next-step",
        metavar="TEXT",
        default=None,
        help="後で引き受ける担当が次にすることを1文で残す（戻す理由も書く）。省くと、前に残した文を変えない。",
    )
    _arguments.add_force_lease_arg(return_to_inbox)
    _arguments.add_bulk_transition_args(return_to_inbox, action_label="差し戻し")
    return_to_inbox.set_defaults(state=None)
    _arguments.finish_transition_parser(return_to_inbox)

    _arguments.add_adopt_parser(sub)

    reject = _arguments.begin_transition_parser(sub, "reject", "不採用とする", _active_filename_completer)
    _arguments.add_note_args(
        reject,
        help_text="不採用理由のメモ（本文末尾の`## 処理結果`節へ追記する）。--note=VALUE形式で渡すことを推奨。",
    )
    _arguments.add_answer_dispositions_arg(reject)
    _arguments.add_reply_args(reject)
    _arguments.add_review_args(reject)
    reject.add_argument(
        "--commit",
        metavar="SHA",
        default=None,
        help=(
            "ローカルworktreeとリビジョンを検証し、一意な長さの短縮OIDと件名を記録する。短縮OIDと完全OIDのどちらも受理する。"
            "worktreeまたはリビジョンを解決できない場合は終了コード2で状態変更前に停止する。"
            "対象worktreeの絶対パスを--target-repoへ指定して再実行する。"
            "--commit=VALUE形式で渡すことを推奨。"
        ),
    )
    reject.add_argument(
        "--skip-push",
        action="store_true",
        help="管理リポジトリへのプッシュを省略する。",
    )
    reject.add_argument(
        "--if-inbox",
        action="store_true",
        help=(
            "プル後も全対象がinboxにある場合だけ不採用とし、processingへ移った対象があれば全体を変更しない。"
            "--allとは併用できない。"
        ),
    )
    reject.add_argument("--expect-revision", metavar="OID", help=argparse.SUPPRESS)
    _arguments.add_force_lease_arg(reject)
    _arguments.add_bulk_transition_args(reject, action_label="不採用")
    _arguments.finish_transition_parser(reject)

    rm = _arguments.begin_transition_parser(sub, "rm", "削除する", _removable_filename_completer, single="個別削除")
    _arguments.add_bulk_transition_args(rm, action_label="削除")
    rm.set_defaults(state=None)
    rm.add_argument(
        "--force",
        action="store_true",
        help="processing状態のファイルも削除する（指定しない場合は保護して削除を拒否する）。",
    )
    _arguments.add_note_args(
        rm,
        help_text="削除の理由を記録するメモ。`--note=VALUE`の形式で渡すことを推奨する。",
    )
    _arguments.finish_transition_parser(rm, all_scope="削除対象")


def _add_mq_edit_parsers(sub: Any) -> None:
    edit = _atk_help.add_command(sub, "edit", **_atk_help.HELP["atk wi edit"])
    edit.add_argument(
        "filename",
        metavar="FILENAME",
        nargs="?",
        default=None,
        help=("編集するファイル名。省略すると、inboxで最も新しい項目を$EDITORで開く。"),
    ).completer = _editable_filename_completer  # type: ignore[attr-defined]
    edit.add_argument(
        "--draft-base",
        nargs=2,
        metavar=("BRANCH", "OID"),
        help="調べ直したブランチと完全OID。投入時と同じ照合をして記録する。",
    )
    edit.add_argument("--force", action="store_true", help="--draft-baseの照合の拒否を警告にして保存する。")
    edit.add_argument(
        "--body-file",
        metavar="PATH",
        default=None,
        help=('置き換える本文か、--appendで足す本文のファイル。マージ指定を解くには、frontmatterにmerge_branch: ""を書く。'),
    )
    edit.add_argument(
        "--from-wi", action="append", metavar="WI", help="--appendと一緒に派生元を追加する。WIごとに--from-wiを付ける。"
    )
    edit.add_argument(
        "--append",
        action="store_true",
        help=("--body-fileの内容を追記する。"),
    )
    edit.add_argument(
        "--cooldown-until",
        metavar="DATETIME",
        default=None,
        help=(
            "AWIをこの日時（時差付きISO 8601）まで着手させない。"
            "--cooldown-reasonと組で使う。空文字列で解除する。"
            "処理中のAWIに付けられるのは2回まで。"
        ),
    )
    edit.add_argument("--cooldown-reason", metavar="TEXT", default=None, help=_REASON_HELP)
    edit.add_argument("--recheck", action="store_true", help=_RECHECK_HELP)
    _add_wait_release_arg(edit)
    edit.add_argument(
        "--move-user-comment",
        metavar="PATH",
        default=None,
        help=(
            "「## ユーザーコメント」を本文の「## ユーザー発言の逐語引用」へ移した後に、元のコメントのファイルを渡して節を消す。"
            "内容が一致しなければ保存しない。"
        ),
    )
    edit.add_argument(
        "--detail",
        "--detailed",
        dest="detail",
        action="store_true",
        help=("詳細化した本文を保存し、詳細化を終えた印を付ける。"),
    )
    edit.add_argument(
        "--drop-append",
        metavar="ID",
        type=_unread_appends.append_id,
        action="append",
        default=None,
        help=(
            "原稿に無い追記を示して保存を断られた時に、読んで、取り込み済みか不要と確かめた追記のIDを渡す（反復可）。"
            "示されていない追記があれば、また断る。"
        ),
    )
    edit.add_argument(
        "--dry-run",
        action="store_true",
        help=("保存せずに、置き換えか追記を検証して結果を示す。"),
    )
    _arguments.add_target_repo_arg(edit, help_extra="指定時は対象ファイル名のfrontmatterと一致するか検証する。")
    edit.set_defaults(subparser=edit)
    _add_opening_output_arg(edit)

    check = _atk_help.add_command(sub, "check-after-release", **_atk_help.HELP["atk wi check-after-release"])
    check.add_argument(
        "filename", metavar="FILENAME", help="確認を分ける元のAWI（`inbox`・`processing`・`hold`のいずれか）。"
    ).completer = _active_filename_completer  # type: ignore[attr-defined]
    check.add_argument(
        "--body-file",
        metavar="PATH",
        type=pathlib.Path,
        required=True,
        help="未確認の完成条件（元の文のまま）、見る場所、操作、合格と不合格の基準を書いたUTF-8ファイル。",
    )
    check.add_argument(
        "--at", metavar="DATETIME", required=True, help="確かめ始める期日（時差付きISO 8601）。この時刻まで選定されない。"
    )
    check.add_argument(
        "--branch",
        metavar="NAME",
        help="元の実装がこのブランチへ公開されるまで選定しない。既定は元のAWIのブランチ（リリースを待つ時は`master`など）。",
    )
    check.set_defaults(subparser=check)

    set_dependencies = _atk_help.add_command(sub, "set-dependencies", **_atk_help.HELP["atk wi set-dependencies"])
    set_dependencies.add_argument(
        "filename",
        metavar="FILENAME",
        help="更新する`inbox`・`processing`・`hold`のいずれかにあるAWIファイル名。",
    ).completer = _active_filename_completer  # type: ignore[attr-defined]
    set_dependencies.add_argument(
        "--depends-on",
        metavar="FILENAME",
        action="append",
        default=None,
        help="処理完了を待つキュー項目（依存一覧全体を置換する）。複数回指定でき、--add・--remove無指定で省略時は依存を全て解除する。",
    )
    set_dependencies.add_argument(
        "--add",
        dest="add_depends_on",
        metavar="FILENAME",
        action="append",
        default=None,
        help="既存の依存を保ったまま追加するキュー項目。複数回指定可。--depends-onとは併用できない。",
    )
    set_dependencies.add_argument(
        "--remove",
        dest="remove_depends_on",
        metavar="FILENAME",
        action="append",
        default=None,
        help="既存の依存から外すキュー項目。複数回指定可。--depends-onとは併用できない。",
    )
    _arguments.add_target_repo_arg(
        set_dependencies, help_extra="作業ツリーの中では、対象のWIがそのリポジトリのものかを確かめる。"
    )
