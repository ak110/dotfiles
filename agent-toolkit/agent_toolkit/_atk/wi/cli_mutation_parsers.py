import argparse
from typing import Any

from agent_toolkit._atk.wi.cli_parser_support import (
    _active_filename_completer,
    _add_opening_output_arg,
    _cooldown_days,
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


def _add_wi_add_parser(sub: Any) -> None:
    add = _atk_help.add_command(sub, "add", **_atk_help.HELP["atk wi add"])
    add.add_argument(
        "--body-file",
        metavar="PATH",
        action="append",
        default=None,
        help=(
            "本文を記載したファイルのパス。複数回指定すると複数件を投入する。"
            "引用符・改行を含む長文をシェルのエスケープを介さずに渡す場合に使う。"
        ),
    )
    placement = add.add_mutually_exclusive_group()
    placement.add_argument(
        "--batch",
        action="store_true",
        help=(
            "`atk wi show --all`の出力形式で複数エントリを一括登録する。"
            "移行・復元用途であり、frontmatter・本文を原文保持で取り込み"
            "（target_commitの再取得・UWI見出しの再生成を行わない）、"
            "ファイル名は取り込み先と衝突しない限り元名を維持する。"
            "対象リポジトリは各エントリのfrontmatterのtarget_repoだけを用いる。"
            "--type・--scope・--question-type・--choices・--depends-on・"
            "--cooldown-until・--cooldown-reason・--target-repo・--sourceとは併用できない。"
            "show形式は可逆な直列化ではないため、本文が完全なshow形式エントリの引用を含む場合に"
            "エントリ境界を誤って分割し得る点と、元ファイル末尾の改行の有無・連続空行・"
            "構造見出し（`# awi`・`# uwi`・`## target_repo: ...`）と同形の末尾行を"
            "復元できない点は限界として許容する。"
            "改行はCRLF・単独CRを含む入力もLFへ正規化して保存する。"
        ),
    )
    placement.add_argument(
        "--draft-base",
        nargs=2,
        metavar=("BRANCH", "OID"),
        help=(
            "宛先worktreeに実在するrefs/heads/<ブランチ>か / を含まないローカルブランチ名と、調査で固定した完全OID。"
            "宛先と異なるブランチでは、その先端か祖先のOIDを指定する。"
            "共通祖先から取得済みの宛先refまでに変わったパスと原稿ごとの本文が挙げるリポジトリ相対パス"
            "（ファイルはそのパス、ディレクトリは直下、`<名前空間>:<スキル>/...`は`<名前空間>/skills/<スキル>/...`）が"
            "重ならなければ受け付け、"
            "照合しなかった変更を本文の「調査結果と判断根拠」へ書き添える。"
            "--dry-runでは系統・先端との食い違いを警告にして冒頭の抽出と原稿の検証を続け、保存時に同じ照合で拒否する。"
        ),
    )
    add.add_argument(
        "--batch-source-file",
        metavar="PATH",
        action="append",
        help="--batch専用。独立に保存した完全なshow形式の元原稿を指定し、対象名と本文を保存前に照合する。複数指定可。",
    )
    add.add_argument(
        "--batch-same",
        metavar="NAME",
        action="append",
        help=(
            "--batch専用。入力の見出しのファイル名NAMEを、同名の既存項目と同じ項目として取り込まない。複数指定可。"
            "同名の既存項目は、保存内容が一致すれば省き、対象・種類・作成元のいずれかが違えば別の項目として再採番する。"
            "3属性が一致し内容が違う時だけ判別できないため、これか--batch-distinctで解消するまで取り込みを拒む。"
            "判別できない衝突以外の名前への指定はエラーにする。"
        ),
    )
    add.add_argument(
        "--batch-distinct",
        metavar="NAME",
        action="append",
        help=(
            "--batch専用。入力の見出しのファイル名NAMEを、同名の既存項目と別の項目として再採番して取り込み、"
            "同じ入力内のdepends_onを新しい名前へ書き換える。複数指定可。"
            "--batch-sameと同じく、対象・種類・作成元が一致し内容が違う衝突の名前だけに指定できる。"
        ),
    )
    add.add_argument(
        "--force",
        action="store_true",
        help="宛先と同じ系統の--draft-baseの照合（祖先でない、参照パスとの重なり、参照パスの欠落）だけを警告にして基点のまま保存する。",
    )
    add.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "本文と引数の検証だけを行い、private-notes、remoteおよび対象リポジトリのいずれも変更せずに終了する。"
            "原稿ごとの冒頭抜粋を標準出力とmanaged-tempへ出し、AWIでは先送りの候補を標準出力へ示す。"
            "--opening-outputが無い時の冒頭抜粋は「出力保存先:」と同じディレクトリに置き、"
            "単一原稿ではdraft-opening.md、複数原稿では--body-fileの入力順に1から数えたdraft-opening-<番号>.mdとする。"
            "その実行の標準出力と標準エラーの警告・次の操作（複数原稿でも1ファイル）をmanaged-tempへ保存し、最後の行に「出力保存先:」で絶対パスを示す。"
            "検証が成立しない場合と、冒頭・出力の保存に失敗した場合は終了コード1で終わる。--batchとは併用できない。"
        ),
    )
    add.add_argument(
        "--type",
        choices=_wi_constants.WI_TYPES,
        default=None,
        help="投入する種別。省略時はawiとして投入する。uwiを指定すると確認事項として投入する。",
    )
    add.add_argument(
        "--scope",
        metavar="NAME",
        default=None,
        help="UWIの適用範囲を表す識別子。`--type=uwi`でのみ指定できる。",
    )
    add.add_argument(
        "--question-type",
        metavar="{" + ",".join(_wi_constants.NEW_QUESTION_TYPES) + "}",
        default=None,
        help=(
            "UWIの回答形式。`--type=uwi`では必須とし、`--type=uwi`でのみ指定できる。"
            "選択肢から選ぶ問いは`choice`（`--choices`も指定する）、2択の可否を問う問いは`yes-no`とする。"
            "実施済みの対応への事後承認は`post-approval`とし、固定二択を使う。"
            "回答を求めない作業結果の報告は`report`とし、保存した時点で`adopted`にする。"
            "選択肢に無い回答は回答欄で受ける。"
        ),
    )
    add.add_argument(
        "--choices",
        metavar="A,B,C",
        action="append",
        default=None,
        help=(
            "UWIの選択肢を指定順に保存する。`--question-type=choice`で必要となる。"
            "ASCIIカンマ区切り（--choices A,B,C）と反復指定（--choices A --choices B,C）を使える。"
        ),
    )
    add.add_argument(
        "--depends-on",
        metavar="FILENAME",
        action="append",
        default=None,
        help="AWIが処理完了を待つキュー項目。--type=awiでのみ指定でき、複数回指定できる。",
    )
    add.add_argument(
        "--cooldown-until",
        metavar="DATETIME",
        default=None,
        help=(
            "通常AWIの初回保存へ冷却期限を設定する。タイムゾーン付きISO 8601日時を指定し、"
            "複数の--body-fileへ共通適用する。空文字列・UWI・--batchとの併用は拒否する。"
            "本文frontmatterのcooldown_untilでは指定できない。--cooldown-reasonとの併用が必須。"
        ),
    )
    add.add_argument(
        "--cooldown-reason",
        metavar="TEXT",
        default=None,
        help=(
            "冷却期限が解ける契機（待ちが解ける出来事と、日付の根拠）を1行で記録する。期限を付ける時は必須で、"
            "期限と一緒にfrontmatterのcooldown_reasonへ保存し、`atk wi list`に期限と並べて表示する。"
            "冷却期限は時間の経過か外部の出来事で解ける待ちにだけ使う。"
            "競合・追随・修正のように作業で解ける条件は、担当を割り当てるか`atk wi set-dependencies`で依存を付ける。"
        ),
    )
    add.add_argument(
        "--hold",
        action="store_true",
        help=(
            "AWIをinboxでなくholdへ保存し、保存した時点から自動処理の対象に入れない。"
            "保存後に本文を仕上げてから`atk wi unhold`で戻す場合に使う。"
            "UWI・--batch・--process-wi-timingとは併用できない。"
        ),
    )
    add.add_argument(
        "--detailed",
        action="store_true",
        help=(
            "AWIへ詳細化済みの印（frontmatterのdetailed: true）を付ける。"
            "計画を作る時点でadd-awi-by-userと同じ水準へ詳細化した本文を新規に保存する場合に使い、"
            "選定後の詳細化の対象から外す。UWI・--batchとは併用できない。"
        ),
    )
    add.add_argument(
        "--source",
        metavar="NAME",
        default=None,
        help=(
            "投入元の識別子をfrontmatterのsourceへ記録する。"
            "エージェント環境の通常追加では、起動中の作業かスキルの名前（プラグイン接頭辞なし）が必須。"
            "例: --source=add-awi-by-user、該当が無ければ--source=agent。"
            "エージェント環境で未指定かhumanの場合は、警告してagentとして保存する。人間の直接投入ではsourceを省略する。"
            "本文先頭のfrontmatterに source がある場合は本オプションより優先する。"
        ),
    )
    add.add_argument(
        "--process-wi-timing",
        choices=("this-run", "next-run"),
        help=(
            "process-wiの単回実行で、AWIを実行の対象へ加える（this-run）か、"
            "キューに残す（next-run）かの指定。単回実行で省略するとnext-runとして通知する。"
            "常駐のprocess-loopには対象の区切りが無いため指定せず投入する（指定は警告して無視する）。"
        ),
    )
    _arguments.add_target_repo_arg(
        add,
        help_extra=(
            "通常は対象リポジトリのディレクトリ（worktree）のパスを指定し、URLはローカルにcloneが無い時だけ使う。"
            "ローカルパス指定時は指定worktree、正規化リモートURL指定時は"
            "ローカルHEADを持たないリポジトリ識別子として解決する。"
            "実行元worktreeのorigin以外の登録リモートだけに一致するURLは警告付きで受理する。"
            "frontmatterにtarget_repoが明示されていない場合のfallback値として扱う。"
        ),
        resolved_by_consumer=True,
    )
    add.add_argument(
        "--target-branch",
        metavar="BRANCH",
        default=None,
        help=(
            "宛先の系統（repository登録のbranchesの名前）。系統を登録したrepository宛てで省略するとdefault_branchの系統で保存する。"
            "登録に無い名前と、系統を登録していないrepository宛ての指定は保存前に拒否する。"
            "本文先頭のfrontmatterに target_branch がある場合は本オプションより優先する。"
        ),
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
    hold.add_argument(
        "--state",
        choices=(_wi_constants.WI_STATE_PROCESSING, _wi_constants.WI_STATE_ADOPTED, _wi_constants.WI_STATE_REJECTED),
        default=None,
        help=(
            "終了した項目、またはエージェント環境で処理中の項目を保留する場合に指定する。"
            "省略時はinboxまたはprocessingから保留する。ただしエージェント環境ではprocessingの項目を保留せず失敗する。"
            "--allとは併用できない。"
        ),
    )
    hold.add_argument(
        "--reason",
        metavar="TEXT",
        default=None,
        help=(
            "保留の理由と解除の予定（編集中、回答待ちなど）を1行で記録する。"
            "保留した主体（会話の識別子）と時刻は指定によらず記録し、`atk wi list`に表示する。"
        ),
    )
    _arguments.add_bulk_transition_args(hold, action_label="保留")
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
        "--cooldown-days",
        type=_cooldown_days,
        default=None,
        metavar="DAYS",
        help=(
            "時間の経過か外部の出来事で解ける待機のため、指定日数（3以上）だけ再処理対象から除外する。"
            "--cooldown-reasonとの併用が必須。省略すると保存済みの期限と契機を外す。"
        ),
    )
    return_to_inbox.add_argument(
        "--cooldown-reason",
        metavar="TEXT",
        default=None,
        help=(
            "冷却期限が解ける契機（待ちが解ける出来事と、日付の根拠）を1行で記録する。期限を付ける時は必須で、"
            "期限と一緒にfrontmatterのcooldown_reasonへ保存し、`atk wi list`に期限と並べて表示する。"
            "冷却期限は時間の経過か外部の出来事で解ける待ちにだけ使う。"
            "競合・追随・修正のように作業で解ける条件は、担当を割り当てるか`atk wi set-dependencies`で依存を付ける。"
        ),
    )
    return_to_inbox.add_argument(
        "--state",
        choices=(_wi_constants.WI_STATE_REJECTED, _wi_constants.WI_STATE_ADOPTED),
        default=None,
        help="adoptedまたはrejectedから差し戻す場合に指定する。省略時はprocessingから差し戻す。--allとは併用できない。",
    )
    _arguments.add_bulk_transition_args(return_to_inbox, action_label="差し戻し")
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
    rm.add_argument(
        "--state",
        choices=_wi_constants.WI_STATES,
        default=None,
        help="個別削除で探索する状態を明示する。--allとは併用できない。",
    )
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
    effect = _atk_help.add_command(sub, "effect-check", **_atk_help.HELP["atk wi effect-check"])
    effect.add_argument("filenames", metavar="FILENAME", nargs="+", help="効果を記録する採用済みAWIのファイル名（1件以上）")
    effect.add_argument(
        "--worktree", help="対応commitの変更ファイルを確かめる対象リポジトリの作業ツリー。省略時はカレントディレクトリ。"
    )
    effect.add_argument("--file", help="対応commitで変更したリポジトリ相対パス。省略時は作業項目の全体へ判定を記録する。")
    effect.add_argument(
        "--verdict", required=True, choices=("pending", "confirmed", "insufficient", "not_required"), help="効果の判定"
    )
    effect.add_argument("--checked-on", help="判定日（YYYY-MM-DD）。省略時は実行日（ローカル日付）。")
    effect.add_argument("--review-record", required=True, help="判定した振り返りの記録位置")
    effect.add_argument("--corrective-awi", help="効果不足の是正先AWIの保存済みファイル名")
    effect.add_argument("--reason", help="判定の理由（pending・not_requiredでは必須）")
    edit = _atk_help.add_command(sub, "edit", **_atk_help.HELP["atk wi edit"])
    edit.add_argument(
        "filename",
        metavar="FILENAME",
        nargs="?",
        default=None,
        help=(
            "編集対象のファイル名（inbox・processing・holdいずれも対象）。"
            "--body-fileとともに指定すると非対話で編集する。"
            "省略時はinbox配下で最終追加のファイル（ファイル名順で最大）を$EDITORで編集する。"
        ),
    ).completer = _editable_filename_completer  # type: ignore[attr-defined]
    edit.add_argument(
        "--draft-base",
        nargs=2,
        metavar=("BRANCH", "OID"),
        help="AWIを調べ直した宛先ブランチと完全OID。投入時と同じ基点の照合を行い、target_commitに記録する。",
    )
    edit.add_argument("--force", action="store_true", help="--draft-baseの拒否を警告に変えて指定した基点を記録する。")
    edit.add_argument(
        "--body-file",
        metavar="PATH",
        default=None,
        help=(
            "UTF-8ファイルの内容を本文として読み込む。"
            "先頭frontmatterで明示したメタデータだけを更新し、未指定メタデータを保持する。"
            "エージェントはsourceを空にできない。書式例: source: add-awi-by-user。"
        ),
    )
    edit.add_argument(
        "--append",
        action="store_true",
        help="FILENAMEの元のraw bytesを保ち、--body-fileの本文を追記する。UWIの質問は回答欄の前の経過節へ追記する。",
    )
    edit.add_argument(
        "--cooldown-until",
        metavar="DATETIME",
        default=None,
        help=(
            "inbox・holdのAWIの再処理抑制期限をタイムゾーン付きISO 8601日時で設定する。"
            "期限の設定には--cooldown-reasonが必須。空文字列で期限と契機を解除する。UWIでは空文字列による解除だけを受け付ける。"
        ),
    )
    edit.add_argument(
        "--cooldown-reason",
        metavar="TEXT",
        default=None,
        help=(
            "冷却期限が解ける契機（待ちが解ける出来事と、日付の根拠）を1行で記録する。期限を付ける時は必須で、"
            "期限と一緒にfrontmatterのcooldown_reasonへ保存し、`atk wi list`に期限と並べて表示する。"
            "冷却期限は時間の経過か外部の出来事で解ける待ちにだけ使う。"
            "競合・追随・修正のように作業で解ける条件は、担当を割り当てるか`atk wi set-dependencies`で依存を付ける。"
        ),
    )
    edit.add_argument(
        "--move-user-comment",
        metavar="PATH",
        default=None,
        help=(
            "整理に使ったユーザーコメントの本文を保存したUTF-8ファイルを受け取る。"
            "保存済みの`## ユーザーコメント`がこの内容と一致し、その全行が--body-fileの本文の"
            "`## ユーザー指摘の逐語引用`に連続して含まれる時だけ、コメント節を削除して保存する。エージェント環境でも使える。"
            "満たさない時は保存しない。比較では改行の種類、コメントの前後の空行、本文側の行頭の引用記号（`>`と空白1つ）だけを無視する。"
            "--body-fileとの併用が必須で、--appendとは併用できない。"
        ),
    )
    edit.add_argument(
        "--detail",
        action="store_true",
        help=(
            "計画を作る時点で詳細化したAWIの本文を保存し、詳細化済みの印（frontmatterのdetailed: true）を付ける。"
            "--body-fileとの併用が必須で、--append・--cooldown-untilとは併用できない。UWIには指定できない。"
        ),
    )
    edit.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "FILENAMEと--body-fileによる本文置換または追記（--append）を保存と同じ検証にかけ、保存せずに結果を返す。"
            "private-notesとremoteを変えず、更新同期（pull）もしない。"
            "追記では手元の現在の本文に保存と同じ位置で挿入し、追記原稿と挿入される追記本文を標準出力に示す。"
            "本文置換では冒頭抜粋を標準出力とmanaged-tempへ出し、--opening-outputが無い時は「出力保存先:」と同じディレクトリのdraft-opening.mdに置く。"
            "その実行の標準出力と標準エラーの警告・次の操作をmanaged-tempへ保存し、最後の行に「出力保存先:」で絶対パスを示す。"
            "保存に失敗した場合は非0で終了する。--cooldown-untilとは併用できない。"
        ),
    )
    _arguments.add_target_repo_arg(edit, help_extra="指定時は対象ファイル名のfrontmatterと一致するか検証する。")
    edit.set_defaults(subparser=edit)
    _add_opening_output_arg(edit)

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
        help="処理完了を待つキュー項目。複数回指定でき、省略時は依存を全て解除する。",
    )
    _arguments.add_target_repo_arg(set_dependencies, help_extra="省略時は現在の作業リポジトリと一致するか確かめる。")

    observation = _atk_help.add_command(sub, "record-observation", **_atk_help.HELP["atk wi record-observation"])
    observation.add_argument("filename", metavar="FILENAME", help="再開記録を更新する未終了AWI。")
    observation.add_argument("resume", choices=("needs-verify", "reimplement"), help="観測だけを再開するか、再実装へ戻すか。")
    observation.add_argument("--body-file", required=True, metavar="PATH", help="見出しと再開区分を含まない記録の詳細。")
    _arguments.add_target_repo_arg(observation, help_extra="省略時は現在の作業リポジトリと一致するか確かめる。")

    set_priority = _atk_help.add_command(sub, "set-priority", **_atk_help.HELP["atk wi set-priority"])
    set_priority.add_argument(
        "filename",
        metavar="FILENAME",
        help="更新する`inbox`・`processing`・`hold`のいずれかにあるAWIファイル名。",
    ).completer = _active_filename_completer  # type: ignore[attr-defined]
    set_priority.add_argument(
        "priority",
        choices=("urgent", "normal"),
        help="`urgent`は現にある支障やデータ損失の危険、通常の着手前に見込まれる無視できない害の再発を根拠で示せる項目、`normal`は優先の解除。",
    )
    set_priority.add_argument("--reason", metavar="TEXT", help="urgentで必須。影響・証拠・解除条件をまとめた本文。")
    set_priority.add_argument(
        "--expect",
        choices=("urgent", "normal"),
        help="更新前に想定する優先区分。今の区分と異なれば更新せずに失敗する（他の更新を上書きしない）。",
    )
    set_priority.add_argument(
        "--operation-id",
        metavar="ID",
        help="操作の識別子。同じ識別子で適用済みなら何も変えずに成功する（途中で止まった操作の再実行用）。",
    )
    _arguments.add_target_repo_arg(set_priority, help_extra="省略時は現在の作業リポジトリと一致するか確かめる。")
