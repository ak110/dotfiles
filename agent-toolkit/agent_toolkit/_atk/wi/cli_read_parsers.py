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


def _add_created_since_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--since",
        "--created-since",
        dest="created_since",
        type=datetime.date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="この日以後に投入した項目に絞る（ファイル名の日付で決め、日付のない旧名は含めない）。",
    )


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
    wait.add_argument(*_arguments.READ_TARGET_REPO_OPTIONS, metavar="ID", help="新着AWIを待つ対象リポジトリ。")
    wait.add_argument("--timeout", type=float, required=True, metavar="SECONDS", help="待機上限（秒）。0は開始時の照会のみ。")
    wait.set_defaults(subparser=wait)

    list_ = _atk_help.add_command(sub, "list", allow_abbrev=False, **_atk_help.HELP["atk wi list"])
    _arguments.add_target_repo_arg(list_, multiple=True, allow_all=True, read_only=True)
    list_.add_argument(
        "--configured-repos",
        action="store_true",
        help="process-loopの対象に登録した全リポジトリを読む。--target-repoとは併用できない。",
    )
    list_.add_argument(
        "--snapshot-output",
        type=pathlib.Path,
        metavar="JSON",
        help="絞り込む前の全WIの名前を、開始時集合のJSONとして保存する。",
    )
    list_.add_argument(
        "--new-since",
        type=pathlib.Path,
        metavar="JSON",
        help="開始時集合のJSONにない、新しい項目だけを示す。",
    )
    list_.add_argument(
        "--type",
        choices=("all", *_wi_constants.WI_TYPES),
        action="append",
        default=None,
        help="種別で絞る。",
    )
    list_.add_argument(
        "--state",
        "--status",
        dest="status",
        type=_wi_filters.parse_read_state_filter,
        metavar="STATE",
        action="append",
        default=None,
        help=(
            "状態で絞る（カンマ区切りか反復）。activeはinbox・processing・hold、processableはinbox・processing。"
            "省略時はactive（期間を指定した時は採用・不採用）。"
        ),
    )
    _arguments.add_all_states_arg(list_)
    list_.add_argument("--limit", type=int, metavar="N", help="先頭からN件まで表示し、残りの件数を標準エラーに出す。")
    list_.add_argument(
        "--answered",
        choices=("all", "yes", "no"),
        action="append",
        default=None,
        help="UWIの回答の有無で絞る。",
    )
    _add_created_since_arg(list_)
    _add_closed_range_args(list_, "表示")
    _arguments.add_source_arg(list_, multiple=True)
    _add_target_branch_filter_arg(list_)
    list_.add_argument(
        "--user-comment",
        choices=("all", "yes", "no"),
        default="all",
        help=("「## ユーザーコメント」のあるAWIで絞る。"),
    )
    list_.add_argument(
        "--merge-branch",
        choices=("all", "yes", "no"),
        default="all",
        help=("取り込み待ちのマージ用AWIで絞る（--source=implementでは網羅できない）。"),
    )
    list_.add_argument(
        "--selection-candidates",
        action="store_true",
        help=(
            "着手の候補を優先度（high・normal・low）と登録の古い順に全件、JSON Linesで示す。--state=processableと対象を付ける。"
            "readyがtrueでstateがinboxのものだけを新しく着手できる。"
        ),
    )
    output = list_.add_mutually_exclusive_group()
    output.add_argument(
        "--count",
        action="store_true",
        help="件数だけを出す。",
    )
    output.add_argument(
        "--summary-only",
        action="store_true",
        help="ファイル名と要約を1件1行のJSON Linesで出力する。" + _SUMMARY_OUTCOME_HELP,
    )
    output.add_argument(
        "--jsonl",
        action="store_true",
        help="JSON Linesで出す。",
    )
    output.add_argument(
        "--no-jsonl",
        action="store_true",
        help="テキストで出す。",
    )
    list_.add_argument(
        "--with-staleness",
        action="store_true",
        help="調査の基点（target_commit）から後の変更の情報を加える。",
    )
    list_.add_argument(
        "--staleness-for",
        action="append",
        metavar="FILENAME",
        help=("指定したWIだけについて、調査の基点から後の変更の情報を返す（反復可）。"),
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
        read_only=True,
        help_extra="FILENAME指定時は明示的照会として扱い、省略時の限定を適用しない。",
    )
    show_output = show.add_mutually_exclusive_group()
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
        "--thread",
        action="store_true",
        help="ファイル名を指定し、同じ依頼から分けたWIも含め、元の依頼から質問・回答・作業結果まで続けて表示する。",
    )
    show_output.add_argument(
        "--full",
        action="store_true",
        help="frontmatterの全項目と本文を表示する。別環境に移す時に使う（--allでも全項目を表示）。",
    )
    show_output.add_argument(
        "--meta",
        action="store_true",
        help="本文を除き、frontmatterの全項目だけを表示する。",
    )
    show_output.add_argument(
        "--history",
        action="store_true",
        help="本文の後に経緯を時刻付きで表示する。--fullとは別に実行する。省略時は経緯があれば末尾に件数だけを表示する。",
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
        type=_wi_filters.parse_read_state_filter,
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
    _arguments.add_all_states_arg(grep)
    grep.add_argument(
        "-n", action="store_true", help="一致行に行番号を付ける（既定）。件数・ファイル名・要約の出力には影響しない。"
    )
    grep.add_argument("-i", "--ignore-case", action="store_true", help="大文字小文字を無視して検索する。")
    grep.add_argument(
        "--user-text",
        action="store_true",
        help="ユーザーが書いた部分だけを検索し、一致した発話を1回ずつ、出所を付けて全文で出力する。"
        "対象は、UWIへの投稿、ユーザーコメント、ユーザー発言の逐語引用、投入元のないAWIの起票時の本文である。"
        "起票時の本文は、エージェントが書いたものも混じるため`書き手は未確認`と示す。"
        "`-c`と`--summary-only`の件数は、行でなく発話で数える。",
    )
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
        "-eで複数の語を渡すと、当たった語の`patterns`も加える。"
        "エージェント向けの表示では終了済みの行が合計2KiBを超えると全件を保存し、未終了の項目を優先して表示する。"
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
        type=_wi_filters.parse_read_state_filter,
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
    _add_created_since_arg(grep)
    _add_closed_range_args(grep, "検索")
    _add_target_branch_filter_arg(grep)
    _arguments.add_target_repo_arg(grep, allow_all=True, read_only=True)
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
    reply.add_argument(
        "--post",
        metavar="ID",
        default=None,
        help=(
            "読んだ最後のユーザーの投稿のID（`atk wi show`が示す）。"
            "ユーザーの投稿があるUWIでは必須で、今の最後の投稿と違えば投稿しない。"
        ),
    )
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
            "選択肢を2つ以上持つ聞き直しのJSONのパス。question・choices・bodyと、frontmatterのquestion_reviewだけを書け、"
            "ほかのfrontmatterとquestion_typeは拒否する。ユーザーの判断・回答を待つときに使い、"
            "UWIは回答待ちに戻り、依存するAWIも再び止まる。"
        ),
    )
    _arguments.add_review_args(reply)

    _atk_help.add_command(sub, "commit", **_atk_help.HELP["atk wi commit"])
    _atk_help.add_command(sub, "pull", **_atk_help.HELP["atk wi pull"])
