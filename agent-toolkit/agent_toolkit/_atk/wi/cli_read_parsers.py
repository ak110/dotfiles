import argparse
import datetime
import pathlib
from typing import Any

from agent_toolkit._atk.wi.cli_parser_support import (
    _add_mq_read_sync_args,
    _add_target_branch_filter_arg,
    _queue_filename_completer,
    _uwi_filename_completer,
)
lazy from agent_toolkit._atk import help_text as _atk_help
lazy from agent_toolkit._atk.wi import arguments as _arguments
lazy from agent_toolkit._atk.wi import constants as _wi_constants
lazy from agent_toolkit._atk.wi import filters as _wi_filters

_SUMMARY_OUTCOME_HELP = "採用・不採用ならoutcomeにメモの先頭行を最大120字で添える。"
_CLOSED_TIME_HELP = "日時はISO 8601拡張形式で、Tで区切り、時差はZか±hh:mmを指定する（秒と小数6桁までは省略可）。"


def _add_closed_range_args(parser: argparse.ArgumentParser, verb: str) -> None:
    for option, bound in (("--closed-since", "以降"), ("--closed-until", "より前")):
        parser.add_argument(
            option,
            type=_wi_filters.parse_closed_timestamp,
            metavar="DATETIME",
            help=f"採用・不採用の時刻が指定した日時{bound}の項目を{verb}する。" + _CLOSED_TIME_HELP,
        )


def _add_mq_read_parsers(sub: Any) -> None:
    wait = _atk_help.add_command(sub, "wait", allow_abbrev=False, **_atk_help.HELP["atk wi wait"])
    wait.add_argument("--uwi", action="append", default=[], metavar="FILENAME", help="回答を待つUWIの正式名。反復可。")
    wait.add_argument("--new-since", type=pathlib.Path, metavar="PATH", help="新着AWIと比較する開始時集合のJSON。")
    wait.add_argument("--target-repo", metavar="ID", help="新着AWIを待つ対象リポジトリ。")
    wait.add_argument("--timeout", type=float, required=True, metavar="SECONDS", help="待機上限（秒）。0は開始時の照会のみ。")
    wait.set_defaults(subparser=wait)

    list_ = _atk_help.add_command(sub, "list", allow_abbrev=False, **_atk_help.HELP["atk wi list"])
    _arguments.add_target_repo_arg(list_, multiple=True, allow_all=True)
    list_.add_argument(
        "--configured-repos",
        action="store_true",
        help="repositoriesでprocess_loopが有効な登録集合を一括取得する。--target-repoとは併用できない。",
    )
    list_.add_argument(
        "--snapshot-output",
        type=pathlib.Path,
        metavar="JSON",
        help="同じ取得のフィルター適用前の全状態・全種別の対象repoとWI名だけをJSON配列へ保存する。",
    )
    list_.add_argument(
        "--new-since",
        type=pathlib.Path,
        metavar="JSON",
        help="開始時集合のJSONに無い項目だけへ通常の一覧条件を適用する。基準JSONは変更しない。",
    )
    list_.add_argument(
        "--type",
        choices=("all", *_wi_constants.WI_TYPES),
        action="append",
        default=None,
        help="出力対象種別。省略時は全種別を表示する。",
    )
    list_.add_argument(
        "--state",
        "--status",
        dest="status",
        type=_wi_filters.parse_state_filter,
        metavar="STATE",
        action="append",
        default=None,
        help=(
            "frontmatterの状態で表示範囲を限定する（カンマ区切りまたは反復で複数指定可）。期間指定なしで省略した時はactive。期間指定時に省略した時は採用・不採用の両方。"
            "`active`は`inbox`・`processing`・`hold`、`processable`は`inbox`・`processing`を指す。"
            "回答状況での限定は`--answered`で別途行う。"
        ),
    )
    list_.add_argument(
        "--answered",
        choices=("all", "yes", "no"),
        action="append",
        default=None,
        help="UWIの回答状況で限定する。省略時は全ての回答状況を含める。`yes`・`no`指定時はAWIを除外する。",
    )
    list_.add_argument(
        "--created-since",
        type=datetime.date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="ファイル名の投入日が指定日以後のWIだけを表示する。投入日を持たない旧名は含めない。",
    )
    _add_closed_range_args(list_, "表示")
    _arguments.add_source_arg(list_, multiple=True)
    _add_target_branch_filter_arg(list_)
    list_.add_argument(
        "--user-comment",
        choices=("all", "yes", "no"),
        default="all",
        help=(
            "AWIの`## ユーザーコメント`節の有無で限定する。`yes`は空でない節を持つ項目、`no`はそれ以外を対象にする。"
            "コードフェンス内の見出しは節として数えず、節の構造が壊れた項目は`yes`に含める。省略時は`all`。"
        ),
    )
    list_.add_argument(
        "--merge-branch",
        choices=("all", "yes", "no"),
        default="all",
        help=(
            "マージ用AWI（frontmatterの`merge_branch`が空でないAWI）かどうかで限定する。"
            "`yes`はマージ用AWIだけ、`no`はそれ以外（UWIを含む）を対象にする。省略時は`all`。"
            "implementでマージ用へ更新しても`source`は由来の記録として元の値のまま残るため、"
            "取り込み待ちのAWIは`--source=implement`ではなくこの指定で探す。"
            "`--state`と日時の指定を省くとactiveなので、`--merge-branch yes`だけで取り込み待ちを一覧できる。"
        ),
    )
    list_.add_argument(
        "--selection-candidates",
        action="store_true",
        help=(
            "対象のWI選定に使う全候補を、優先度（high・normal・low）と登録の古い順にJSON Linesで表示する。"
            "--state=processableと対象を指定する。閲覧時は--target-branchを省略できる。登録済みの系統の選定に渡す場合は、選定先と同じ系統を指定する。"
            "対象・系統・--snapshot-output・--jsonl・同期の指定以外の一覧条件とは併用できない（実行例を参照）。"
        ),
    )
    output = list_.add_mutually_exclusive_group()
    output.add_argument(
        "--count",
        action="store_true",
        help="エントリ件数を整数のみで出力する（種別ヘッダを抑制する）。",
    )
    output.add_argument(
        "--summary-only",
        action="store_true",
        help="ファイル名と要約を1件1行のJSON Linesで出力する。" + _SUMMARY_OUTCOME_HELP,
    )
    output.add_argument(
        "--jsonl",
        action="store_true",
        help="端末幅によらず同じ形の1件1行のJSON Lines形式で出力する。",
    )
    output.add_argument(
        "--no-jsonl",
        action="store_true",
        help="JSON Linesの代わりに従来のテキスト形式で出力する。",
    )
    list_.add_argument(
        "--with-staleness",
        action="store_true",
        help="メイン向けにtarget_commit以後の履歴の鮮度情報をJSONへ加える。",
    )
    list_.add_argument(
        "--staleness-for",
        action="append",
        metavar="FILENAME",
        help=(
            "YYYYMMDD-HHMMSS-NNN.md形式の指定名だけを直接読み、filenameとstalenessをJSON Linesで返す。"
            "複数件は反復指定する。--state、--target-repo、同期の指定を使える。他の一覧条件・出力は省略値に限る。"
        ),
    )
    _add_mq_read_sync_args(list_)
    list_.set_defaults(subparser=list_)

    show = _atk_help.add_command(sub, "show", **_atk_help.HELP["atk wi show"])
    show.add_argument(
        "filenames",
        metavar="FILENAME",
        nargs="*",
        help="表示するファイル名（複数指定可。省略時は--allの指定が必要）。年月配置を探索し、frontmatterの状態を読む。",
    ).completer = _queue_filename_completer  # type: ignore[attr-defined]
    show.add_argument(
        "--all",
        action="store_true",
        help="対象範囲の全件をtarget_repoごとにグループ化して表示する。",
    )
    _arguments.add_target_repo_arg(
        show,
        multiple=True,
        allow_all=True,
        help_extra="FILENAME指定時は明示的照会として扱い、省略時の限定を適用しない。",
    )
    show_output = show.add_mutually_exclusive_group()
    # 撤去したWIの版の取得・照合の指定。旧い手順の呼び出しを止めないよう受理して読み捨てる。  pyfltr: allow-comment
    for flag in ("--revision-only", "--with-revision"):
        show.add_argument(flag, action="store_true", help=argparse.SUPPRESS)
    for flag in ("--expect-revision", "--expect-revisions"):
        show.add_argument(flag, help=argparse.SUPPRESS)
    show_output.add_argument(
        "--summary-only",
        action="store_true",
        help=(
            "target_repoとファイル名・状態の見出しに続けて、AWIはH1表題、UWIは質問本文の先頭行だけを"
            "省略せずに1行で表示し、frontmatterと他の本文を省く。"
        ),
    )
    show_output.add_argument(
        "--history",
        action="store_true",
        help="本文の後に経緯を時刻付きで表示する。省略時は経緯があれば末尾に件数だけを表示する。",
    )
    show_output.add_argument(
        "--section",
        metavar="H2",
        action="append",
        default=None,
        help=(
            "H2見出し名で指定した節を表示する。複数回指定可。同名の節を全て保持し、フェンス内の見出しは境界としない。"
            "スレッド形式のUWIで`回答`を指定すると、ユーザーの投稿を時刻付きで並べる。"
        ),
    )
    show.add_argument(
        "--type",
        choices=("all", *_wi_constants.WI_TYPES),
        action="append",
        default=None,
        help="出力対象種別。省略時は全種別を表示する。",
    )
    show.add_argument(
        "--state",
        "--status",
        dest="status",
        type=_wi_filters.parse_state_filter,
        metavar="STATE",
        action="append",
        default=None,
        help=(
            "frontmatterの状態で表示範囲を限定する（カンマ区切りまたは反復で複数指定可）。省略時はactiveを対象とする。--all指定時のみ有効。"
            "`active`は`inbox`・`processing`・`hold`、`processable`は`inbox`・`processing`を指す。"
            "FILENAME指定時は本オプションを適用せず年月配置を探索する。"
        ),
    )
    show.add_argument(
        "--answered",
        choices=("all", "yes", "no"),
        action="append",
        default=None,
        help="UWIの回答状況で限定する。省略時は全ての回答状況を対象とする。--all指定時のみ有効。`yes`・`no`指定時はAWIを除外する。",
    )
    _arguments.add_source_arg(show, multiple=True)
    _add_target_branch_filter_arg(show)
    _add_mq_read_sync_args(show)
    show.set_defaults(subparser=show)


def _add_mq_search_and_answer_parsers(sub: Any) -> None:
    grep = _atk_help.add_command(sub, "grep", **_atk_help.HELP["atk wi grep"])
    grep.add_argument(
        "pattern",
        metavar="PATTERN",
        nargs="?",
        default=None,
        help="検索パターン。Pythonの正規表現として、`-F`指定時は固定文字列として解釈する。`-e`とは併用できない。",
    )
    grep.add_argument(
        "-e",
        "--regexp",
        metavar="PATTERN",
        action="append",
        default=None,
        help=(
            "検索パターンを反復指定し、いずれかに一致する行を1回だけ計上する。例: -e alpha -e beta。位置引数とは併用できない。"
        ),
    )
    grep.add_argument("-i", "--ignore-case", action="store_true", help="大文字小文字を無視して検索する。")
    mode = grep.add_mutually_exclusive_group()
    mode.add_argument("-E", action="store_true", dest="regex", help="省略時と同じPythonの正規表現で検索する。")
    mode.add_argument(
        "-F",
        "--fixed-strings",
        action="store_true",
        help="PATTERNの全文字を文字そのものとして扱い、その文字列を含む行を一致とする。`-i`と併用できる。",
    )
    output = grep.add_mutually_exclusive_group()
    output.add_argument(
        "-c",
        "--count",
        action="store_true",
        help="一致した項目ごとに`<ファイル名>:<一致行数>`を出力する（値は項目ごとの一致行数）。",
    )
    output.add_argument(
        "-l",
        "--files-with-matches",
        action="store_true",
        help="一致した項目のファイル名だけを出力する。",
    )
    output.add_argument(
        "--summary-only",
        action="store_true",
        help="一致した項目ごとに`filename`・`summary`・`match_count`・`state`を持つ1件1行のJSON Linesを出力する。"
        + _SUMMARY_OUTCOME_HELP,
    )
    grep.add_argument(
        "--type",
        choices=("all", *_wi_constants.WI_TYPES),
        action="append",
        default=None,
        help="出力対象種別（反復で複数指定可）。省略時は全種別を表示する。",
    )
    grep.add_argument(
        "--state",
        "--status",
        dest="status",
        type=_wi_filters.parse_state_filter,
        metavar="STATE",
        action="append",
        default=None,
        help=(
            "frontmatterの状態で検索範囲を限定する（カンマ区切りまたは反復で複数指定可）。"
            "期間指定なしで省略した時はactive、期間指定時に省略した時は採用・不採用の両方を対象とする。`list`と同じ選択肢を使う。"
        ),
    )
    grep.add_argument(
        "--answered",
        choices=("all", "yes", "no"),
        action="append",
        default=None,
        help="UWIの回答状況で限定する（反復で複数指定可）。省略時は全ての回答状況を含める。`yes`・`no`指定時はAWIを除外する。",
    )
    _arguments.add_source_arg(grep, multiple=True)
    grep.add_argument(
        "--since",
        type=datetime.date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="ファイル名の投入日が指定日以後のWIだけを検索する。投入日を持たない旧名は含めない。",
    )
    _add_closed_range_args(grep, "検索")
    _add_target_branch_filter_arg(grep)
    _arguments.add_target_repo_arg(grep, allow_all=True)
    _add_mq_read_sync_args(grep)
    grep.set_defaults(subparser=grep)

    answer = _atk_help.add_command(sub, "answer", **_atk_help.HELP["atk wi answer"])
    answer.add_argument(
        "filename", nargs="?", help="回答対象のUWIファイル名（省略時は対話モード）"
    ).completer = _uwi_filename_completer  # type: ignore[attr-defined]
    answer.add_argument("answer_body", nargs="?", help="回答本文（省略時は対話モード）")
    _arguments.add_target_repo_arg(answer)

    reply = _atk_help.add_command(sub, "reply", **_atk_help.HELP["atk wi reply"])
    reply.add_argument("filename", metavar="FILENAME", help="投稿するUWIのファイル名").completer = _uwi_filename_completer  # type: ignore[attr-defined]
    reply_input = reply.add_mutually_exclusive_group(required=True)
    reply_input.add_argument(
        "--body-file",
        metavar="PATH",
        default=None,
        help=(
            "返事の本文（見出しを使わない会話の文章）を記載したファイルのパス。回答待ちは変えない。"
            "ユーザーの判断・回答を待たない説明・経過だけに使う（待つなら--question-file）。"
        ),
    )
    reply_input.add_argument(
        "--question-file",
        metavar="PATH",
        default=None,
        help=(
            "選択肢を2つ以上持つ聞き直しのJSONのパス。question・choices・reason・verification・bodyと、自律モードではfrontmatterのquestion_reviewだけを書け、"
            "ほかのfrontmatterとquestion_typeは拒否する。ユーザーの判断・回答を待つときに使い、"
            "UWIは回答待ちに戻り、依存するAWIも再び止まる。"
        ),
    )

    _atk_help.add_command(sub, "commit", **_atk_help.HELP["atk wi commit"])
    _atk_help.add_command(sub, "pull", **_atk_help.HELP["atk wi pull"])
