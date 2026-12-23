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
lazy from agent_toolkit._atk.wi import constants as _wi_constants

_WAITS_REFERENCE = "待ちと押さえの手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある。"
_REASON_HELP = "--cooldown-untilの時刻の根拠と出所（1行）。"
_RECHECK_HELP = (
    "時刻の分からない外部の出来事を待つ。24時間ごとに候補へ戻り、本文の`## 再確認の手順`（必須）で確かめ直す。"
    "--cooldown-untilとは併用できない。"
)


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
            "post-approvalは完了報告（承認の2択が付く）、reportは回答を求めない通知で、どちらも--body-fileで渡す。"
        ),
    )
    add.add_argument(
        "--question-file",
        metavar="PATH",
        action="append",
        default=None,
        help=(
            "質問のUWIのJSON（形は下の例）。choicesは2つ以上。"
            "reasonは「[出所: なし]」か「[出所: ユーザー要件: <出典と変更点>]」で始め、"
            "verificationには実行できる確認コマンドか「不要（理由）」を書く。"
            "複数回指定できる。"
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
    add.add_argument(
        "--start-processing",
        action="store_true",
        help=("保存と同時に着手し、所有を自分のセッションにする。続けないなら`atk wi return-to-inbox`で戻す。"),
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
            "エージェントは必ず付け、当てはまるものがなければagentとする。"
            "人が投入する時とrun-skillの報告では省く。"
        ),
    )
    add.add_argument(
        "--process-wi-timing",
        choices=("this-run", "next-run"),
        help=("process-wiの単回実行だけで使う。今の実行で扱う（this-run）か、キューに残す（next-run）か。"),
    )
    _arguments.add_target_repo_arg(
        add,
        help_extra=("通常は対象の作業ツリーのパスを渡し、URLはローカルにcloneが無い時だけ使う。"),
        resolved_by_consumer=True,
    )
    add.add_argument(
        "--target-branch",
        metavar="BRANCH",
        default=None,
        help=("宛先の系統（登録済みのブランチ名）。省略時は登録のdefault_branch。"),
    )
    add.set_defaults(subparser=add)
    _add_opening_output_arg(add)


def _add_mq_transition_parsers(sub: Any) -> None:
    start_processing = _atk_help.add_command(sub, "start-processing", **_atk_help.HELP["atk wi start-processing"])
    start_processing.add_argument(
        "filenames",
        metavar="FILENAME",
        nargs="*",
        help="処理開始するAWIまたはUWIのファイル名。--allと併用せず、個別指定では1個以上を指定する。",
    ).completer = _inbox_filename_completer  # type: ignore[attr-defined]
    _arguments.add_bulk_transition_args(start_processing, action_label="処理開始")
    _add_user_instruction_arg(start_processing, "保留した項目の着手")
    _arguments.add_target_repo_arg(
        start_processing,
        help_extra="個別指定時はfrontmatterと一致するか検証し、--all指定時は対象を限定する。",
        multiple=True,
    )
    start_processing.set_defaults(subparser=start_processing)

    hold = _atk_help.add_command(sub, "hold", **_atk_help.HELP["atk wi hold"])
    hold.add_argument(
        "filenames",
        metavar="FILENAME",
        nargs="*",
        help="保留するファイル名。--allと併用せず、個別指定では1個以上を指定する。",
    ).completer = _holdable_filename_completer
    _add_user_instruction_arg(hold, "保留")
    _arguments.add_force_lease_arg(hold)
    _arguments.add_bulk_transition_args(hold, action_label="保留")
    hold.set_defaults(state=None)
    _arguments.add_target_repo_arg(
        hold,
        help_extra="個別指定時はfrontmatterと一致するか検証し、--all指定時は対象を限定する。",
        multiple=True,
    )
    hold.set_defaults(subparser=hold)

    unhold = _atk_help.add_command(sub, "unhold", **_atk_help.HELP["atk wi unhold"])
    unhold.add_argument(
        "filenames",
        metavar="FILENAME",
        nargs="*",
        help="保留を解除するファイル名。--allと併用せず、個別指定では1個以上を指定する。",
    ).completer = _hold_filename_completer
    _add_user_instruction_arg(unhold, "保留の解除")
    _arguments.add_bulk_transition_args(unhold, action_label="保留解除")
    _arguments.add_target_repo_arg(
        unhold,
        help_extra="個別指定時はfrontmatterと一致するか検証し、--all指定時は対象を限定する。",
        multiple=True,
    )
    unhold.set_defaults(subparser=unhold)

    return_to_inbox = _atk_help.add_command(sub, "return-to-inbox", **_atk_help.HELP["atk wi return-to-inbox"])
    return_to_inbox.add_argument(
        "filenames",
        metavar="FILENAME",
        nargs="*",
        help="差し戻すファイル名。--allと併用せず、個別指定では1個以上を指定する。",
    ).completer = _returnable_filename_completer  # type: ignore[attr-defined]
    return_to_inbox.add_argument(
        "--cooldown-until",
        metavar="DATETIME",
        default=None,
        help=(
            "既知の時刻まで再処理の対象から外す。タイムゾーン付きISO 8601日時を指定し、--cooldown-reasonとの併用が必須。"
            "--cooldown-untilと--recheckをどちらも省くと保存済みの待ちを変えない。空文字列で期限・根拠・再確認の回数を外す。"
            "processingのAWIへの既知の期限はeditとreturn-to-inboxを合わせて2回まで。3回目は保存せずに拒否する。"
            + _WAITS_REFERENCE
        ),
    )
    return_to_inbox.add_argument("--cooldown-reason", metavar="TEXT", default=None, help=_REASON_HELP)
    return_to_inbox.add_argument("--recheck", action="store_true", help=_RECHECK_HELP)
    _arguments.add_force_lease_arg(return_to_inbox)
    _arguments.add_bulk_transition_args(return_to_inbox, action_label="差し戻し")
    return_to_inbox.set_defaults(state=None)
    _arguments.add_target_repo_arg(
        return_to_inbox,
        help_extra="個別指定時はfrontmatterと一致するか検証し、--all指定時は対象を限定する。",
        multiple=True,
    )
    return_to_inbox.set_defaults(subparser=return_to_inbox)

    _arguments.add_adopt_parser(sub)

    reject = _atk_help.add_command(sub, "reject", **_atk_help.HELP["atk wi reject"])
    reject.add_argument(
        "filenames",
        metavar="FILENAME",
        nargs="*",
        help="不採用とするファイル名。--allと併用せず、個別指定では1個以上を指定する。",
    ).completer = _active_filename_completer  # type: ignore[attr-defined]
    _arguments.add_note_args(
        reject,
        help_text="不採用理由のメモ（本文末尾の`## 処理結果`節へ追記する）。--note=VALUE形式で渡すことを推奨。",
    )
    _arguments.add_answer_dispositions_arg(reject)
    _arguments.add_reply_args(reject)
    reject.add_argument(
        "--commit",
        metavar="SHA",
        default=None,
        help=(
            "ローカルworktreeとrevisionを検証し、一意な長さの短縮OIDと件名を記録する。短縮OIDと完全OIDのどちらも受理する。"
            "worktreeまたはrevisionを解決できない場合は終了コード2で状態変更前に停止する。"
            "対象worktreeの絶対パスを--target-repoへ指定して再実行する。"
            "--commit=VALUE形式で渡すことを推奨。"
        ),
    )
    reject.add_argument(
        "--skip-push",
        action="store_true",
        help="管理リポジトリへのpushを省略する。",
    )
    reject.add_argument(
        "--if-inbox",
        action="store_true",
        help=(
            "pull後も全対象がinboxにある場合だけ不採用とし、processingへ移った対象があれば全体を変更しない。"
            "--allとは併用できない。"
        ),
    )
    # 撤去したWIの版の照合の引数。旧い手順のargvを止めないよう受理して読み捨てる。  pyfltr: allow-comment
    reject.add_argument("--expect-revision", metavar="OID", help=argparse.SUPPRESS)
    _arguments.add_force_lease_arg(reject)
    _arguments.add_bulk_transition_args(reject, action_label="不採用")
    _arguments.add_target_repo_arg(
        reject,
        help_extra="個別指定時はfrontmatterと一致するか検証し、--all指定時は対象を限定する。",
        multiple=True,
    )
    reject.set_defaults(subparser=reject)

    rm = _atk_help.add_command(sub, "rm", **_atk_help.HELP["atk wi rm"])
    rm.add_argument(
        "filenames",
        metavar="FILENAME",
        nargs="*",
        help="削除するファイル名。--allと併用せず、個別削除では1個以上を指定する。",
    ).completer = _removable_filename_completer  # type: ignore[attr-defined]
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
    _arguments.add_target_repo_arg(
        rm,
        help_extra="個別指定時はfrontmatterと一致するか検証し、--all指定時は削除対象を限定する。",
        multiple=True,
    )
    rm.set_defaults(subparser=rm)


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
    check.set_defaults(subparser=check)

    record = _atk_help.add_command(sub, "record-observation", **_atk_help.HELP["atk wi record-observation"])
    record.add_argument(
        "filename", metavar="FILENAME", help="記録する`inbox`・`processing`・`hold`のいずれかにあるAWIファイル名。"
    ).completer = _active_filename_completer  # type: ignore[attr-defined]
    record.add_argument(
        "--resume",
        choices=("observe", "reimplement"),
        default=None,
        help="再開区分。observeは反映後の観測だけが残る（初回の既定）、reimplementは再実装へ戻す。",
    )
    record.add_argument("--commit", metavar="OID", default=None, help="承認HEADに含まれる実装commitの完全OID。")
    record.add_argument(
        "--remaining-file",
        metavar="PATH",
        type=pathlib.Path,
        default=None,
        help="残る条件（未達条件・担当・観測先・契機・手段）を書いたUTF-8ファイル。表示だけに使い、判定には使わない。",
    )
    record.add_argument(
        "--earliest",
        metavar="DATETIME",
        default=None,
        help="観測できる最も早い時刻（タイムゾーン付きISO 8601）か、不明ならunknown。",
    )
    record.add_argument("--deadline", metavar="DATETIME", default=None, help="確認期限。タイムゾーン付きISO 8601。")
    record.add_argument("--plan", metavar="NAME", default=None, help="保存した計画の拡張子付きファイル名か「計画なし」。")
    record.add_argument("--reflected-head", metavar="OID", default=None, help="観測先へ反映した、実装を含む公開済みの完全OID。")
    record.add_argument(
        "--reflected-at", metavar="DATETIME", default=None, help="反映を確かめた時刻。タイムゾーン付きISO 8601。"
    )
    record.add_argument("--reflected-result", metavar="TEXT", default=None, help="反映の結果の原本の所在と、観測した版。")
    record.add_argument("--no-wait", action="store_true", help="観測を待つ理由が残っていないことを記録する。")
    _arguments.add_target_repo_arg(record, help_extra="指定時は対象ファイル名のfrontmatterと一致するか検証する。")
    record.set_defaults(subparser=record)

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
    _arguments.add_target_repo_arg(set_dependencies, help_extra="省略時は現在の作業リポジトリと一致するか確かめる。")
