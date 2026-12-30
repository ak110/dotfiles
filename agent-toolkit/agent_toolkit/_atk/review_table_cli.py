from __future__ import annotations

import argparse
import json
from pathlib import Path

from agent_toolkit._atk import help_text as _atk_help
from agent_toolkit._atk.review_table import (
    _add_rows,
    _path,
    _read_table_text,
    add,
    init,
    list_tables,
    recheck,
    record_decision,
    respond,
    show,
    validate,
)
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan import bundle_kinds as _bundle_kinds
from agent_toolkit._plan import locations as _plan_locations
from agent_toolkit._review.review_table_format import (
    _COLUMN_COUNT,
    _TRACK_INPUT_VALUES,
    _TRACK_READ_VALUES,
    DISPOSITION_VALUES,
    LEVEL_VALUES,
    RECHECK_VERDICTS,
    _decode_cell,
    _normalize_track,
    _parse_text,
    _require_issue_text,
    _row_position,
    decision_body,
    mark_issue,
)
from agent_toolkit._review.table_inputs import is_wi_review_name, require_repair_decisions

_ActionableError = _next_action.ActionableError


def _row_id(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            Check.MISTAKE.explain(
                _next_action.with_next_action(f"row-idが整数ではない: {raw}", "row-idは1以上の整数で指定する")
            )
        ) from error
    if value < 1:
        raise argparse.ArgumentTypeError(
            Check.MISTAKE.explain(_next_action.with_next_action(f"row-idが1未満である: {raw}", "row-idは1以上の整数で指定する"))
        )
    return value


def _add_cell_options(parser: argparse.ArgumentParser, option: str, description: str) -> None:
    parser.add_argument(
        f"--{option}-file",
        metavar="PATH",
        help=f"{description}を記載したファイルのパス。引用符・改行・バッククォートを含む本文をシェルのエスケープを介さず渡す場合に使う。",
    )


def _read_cell_file(option: str, raw_path: str) -> str:
    path = Path(raw_path).expanduser()
    try:
        return path.read_text(encoding="utf-8-sig")
    except OSError as error:
        raise _ActionableError(
            f"{option}の読み込みに失敗した: {raw_path}（{error}）",
            next_action=f"{option}へ読み取れるファイルのパスを指定して再実行する",
        ) from error
    except UnicodeDecodeError as error:
        raise _ActionableError(
            f"{option}をUTF-8として解釈できない: {raw_path}",
            next_action=f"{option}へUTF-8で保存したファイルを指定して再実行する",
        ) from error


def _cell_value(args: argparse.Namespace, dest: str) -> str:
    raw_path = getattr(args, f"{dest}_file", None)
    if raw_path is not None:
        return _read_cell_file(f"--{dest.replace('_', '-')}-file", raw_path)
    return ""


def _required_value(args: argparse.Namespace, option: str) -> str:
    value = _cell_value(args, option)
    if not isinstance(value, str) or not value:
        raise _ActionableError(
            Check.MISTAKE.explain(f"--{option}-fileが指定されていない"),
            next_action=f"--{option}-fileへ本文を記載したファイルのパスを指定する",
        )
    return value


def _read_add_items(raw_path: str, round_value: str, track: str) -> list[list[str]]:
    guidance = "--items-fileへlocation・issueを必須とし、levelを省略できる非空JSON配列をUTF-8で保存して指定する"
    try:
        items = json.loads(_read_cell_file("--items-file", raw_path))
    except json.JSONDecodeError as error:
        raise _ActionableError(
            Check.MISTAKE.explain(f"--items-fileのJSONが不正である: {error}"), next_action=guidance
        ) from error
    if not isinstance(items, list) or not items:
        raise _ActionableError(Check.MISTAKE.explain("--items-fileは非空のJSON配列が必要である"), next_action=guidance)
    rows = []
    for index, item in enumerate(items, start=1):
        if (
            not isinstance(item, dict)
            or not {"location", "issue"} <= item.keys() <= {"location", "issue", "level"}
            or any(not isinstance(value, str) for value in item.values())
        ):
            raise _ActionableError(
                Check.MISTAKE.explain(f"--items-fileの項目{index}のキーか値の型が不正である"), next_action=guidance
            )
        if "level" in item and item["level"] not in LEVEL_VALUES:
            raise _ActionableError(
                Check.MISTAKE.explain(f"--items-fileの項目{index}のlevelが正規値ではない"),
                next_action=f"levelを{', '.join(LEVEL_VALUES)}のいずれかにして再実行する",
            )
        _require_issue_text(item["issue"], f"--items-fileの項目{index}のissue")
        issue = mark_issue(item["issue"], track, item["location"])
        rows.append([round_value, _normalize_track(track), item["location"], issue, item.get("level", ""), "", ""])
    return rows


def build_parser(parent: argparse._SubParsersAction) -> None:
    review = _atk_help.add_command(parent, "review-table", **_atk_help.HELP["atk review-table"])
    sub = _atk_help.add_subcommands(
        review,
        dest="review_table_subcommand",
        required=False,
        show_help_when_missing=True,
    )
    init_parser = _atk_help.add_command(sub, "init", **_atk_help.HELP["atk review-table init"])
    list_parser = _atk_help.add_command(sub, "list", **_atk_help.HELP["atk review-table list"])
    list_parser.add_argument(
        "wi", nargs="?", metavar="WI", help="WIのファイル名。指定すると、名前にそのWIを含む表だけを示す（省略すると全部）。"
    )
    path_help = "記録済みのレビュー指摘管理表の絶対パス。旧名の表を使う場合も、そのパスを指定する。"
    add_command_parser = _atk_help.add_command(
        sub,
        "add",
        allow_abbrev=False,
        **_atk_help.HELP["atk review-table add"],
    )
    for parser, description in (
        (init_parser, "新しく作る表の絶対パス。"),
        (add_command_parser, "新規または追記先の表の絶対パス。"),
    ):
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument("path", nargs="?", help=description)
        target.add_argument(
            "--new-wi",
            nargs=2,
            metavar=("OID", "WI"),
            help="開始時のHEADと先頭WIのファイル名から作業先に新しい表を作る。同名の表があれば変更せずに止まる。",
        )
    add_command_parser.add_argument(
        "--round",
        required=True,
        help="指摘を登録するレビューのラウンド番号。1以上で、同じtrackの指摘の行と有効な判定の最大のラウンド以上の整数を指定する。",
    )
    add_command_parser.add_argument(
        "--track",
        required=True,
        choices=_TRACK_INPUT_VALUES,
        help="指摘を登録するレビューの区分。レビュー工程に対応する正規値から指定する。",
    )
    add_input = add_command_parser.add_mutually_exclusive_group()
    add_input.add_argument(
        "--level",
        choices=LEVEL_VALUES,
        help="指摘レベル。省略時は空で保存する。",
    )
    add_input.add_argument(
        "--items-file",
        metavar="PATH",
        help="1件以上の指摘のUTF-8 JSON配列。各要素は文字列のlocation・issueが必須、levelは任意。"
        "round・trackは全件共通。単数形の--level・--location-file・--issue-fileとは併用できない。",
    )
    for name, description in (
        ("location", "追加する指摘箇所"),
        ("issue", "追加する指摘内容"),
    ):
        _add_cell_options(add_command_parser, name, description)
    respond_parser = _atk_help.add_command(
        sub,
        "respond",
        allow_abbrev=False,
        **_atk_help.HELP["atk review-table respond"],
    )
    respond_parser.add_argument("path", help=path_help)
    respond_parser.add_argument(
        "--row-id",
        type=_row_id,
        help="showが出力した1始まりの行識別子。round・track・location・issueとは併用できない。",
    )
    respond_parser.add_argument(
        "--round",
        help="更新する行を特定するラウンド番号。省略すると他の列だけで行を特定する。",
    )
    respond_parser.add_argument(
        "--track",
        choices=_TRACK_INPUT_VALUES,
        help="更新する行を特定するレビューの区分。省略すると他の列だけで行を特定する。",
    )
    for name, description in (
        ("location", "更新する行を特定する指摘箇所"),
        ("issue", "更新する行を特定する指摘内容"),
    ):
        _add_cell_options(respond_parser, name, description)
    _add_cell_options(respond_parser, "response", "対応要とした指摘へ記録する対応内容")
    _add_cell_options(respond_parser, "no-response-reason", "対応不要とした指摘へ記録する理由")
    respond_parser.add_argument(
        "--decision",
        choices=DISPOSITION_VALUES,
        help="採否。--row-idの行へ、応答の前に単独で、または応答と一緒に記録する。",
    )
    _add_cell_options(respond_parser, "decision", "採否の理由（任意。書き方は問わない）")
    recheck_parser = _atk_help.add_command(
        sub,
        "recheck",
        allow_abbrev=False,
        **_atk_help.HELP["atk review-table recheck"],
    )
    recheck_parser.add_argument("path", help=path_help)
    recheck_parser.add_argument(
        "--row-id",
        type=_row_id,
        required=True,
        help="showが出力した1始まりの行識別子。現在のラウンドより前の、応答済みのレビュー担当の指摘行を指定する。",
    )
    recheck_parser.add_argument(
        "--round",
        required=True,
        help="現在の再レビューのラウンド番号。2以上で、同じtrackの指摘の行と有効な判定の最大のラウンド以上の整数を指定する。",
    )
    recheck_parser.add_argument(
        "--verdict",
        required=True,
        choices=RECHECK_VERDICTS,
        help="レビューイーの応答を確かめた判定。完了、対応不十分または未対応を指定する。",
    )
    _add_cell_options(recheck_parser, "issue", "対応不十分・未対応で必須の、今回のラウンドへ登録する残る問題の指摘内容")
    show_parser = _atk_help.add_command(sub, "show", **_atk_help.HELP["atk review-table show"])
    show_parser.add_argument("path", help=path_help)
    show_parser.add_argument(
        "--row-id", type=_row_id, help="保存順の1始まりの行識別子で表示行を選ぶ。respondと同じ識別子を使う。"
    )
    show_parser.add_argument(
        "--field",
        choices=("decision", "response", "no-response-reason"),
        help="--row-idの行の採否・対応内容・対応不要理由のいずれかをデコード済み全文で表示する。tsv出力形式で使う。",
    )
    show_parser.add_argument(
        "--track",
        choices=_TRACK_READ_VALUES,
        help="表示対象を指定したレビュー区分の行だけに限定する。省略すると全行を表示する。",
    )
    show_parser.add_argument(
        "--round",
        type=int,
        help="表示対象を指定したラウンドに限定する。省略時は全ラウンドを表示し、summaryでは現在と次のラウンドだけを返す。",
    )
    show_parser.add_argument(
        "--format",
        type=lambda value: "jsonl" if value == "json" else value,
        choices=("tsv", "jsonl", "summary"),
        default="tsv",
        help="出力形式。tsvは先頭にrow-idを付けたTSV、jsonlはrow-idとデコード済み各列のJSON Lines。"
        "summaryは現在と次のラウンドを1件のJSONで返す。--roundを指定すると、そのラウンドの登録数・未応答数・応答済み数も返す。"
        "summaryのtrack省略時はexec-review。現在と過去の同じtrackに指摘がある場合は、"
        "previous_findings（過去ラウンドとrow_ids）、history_command（全ラウンドを読む操作）、"
        "repetition_guidance（反復原因の判定先）も返す。"
        "同じtrackの過去ラウンドに指摘がある場合は、直前の指摘ラウンドのrecheck_round、再確認の無い行のrecheck_pending_row_ids・"
        "recheck_pending_count、判定別のrecheck_countsも返す。",
    )
    validate_parser = _atk_help.add_command(sub, "validate", **_atk_help.HELP["atk review-table validate"])
    validate_mode = validate_parser.add_mutually_exclusive_group()
    validate_mode.add_argument(
        "--allow-unanswered",
        action="store_true",
        help=f"未応答行を許容し、{_COLUMN_COUNT}列と複合キーなどの構造だけを検証する。",
    )
    validate_mode.add_argument(
        "--for-repair",
        action="store_true",
        help="修正着手前に、未応答行を許容して表の構造だけを検証する。",
    )
    validate_parser.add_argument("path", help=path_help)


def _write_target(args: argparse.Namespace) -> str:
    path = args.path
    if path is None:
        oid, wi = args.new_wi
        name = f"wi-{oid}-{wi.removesuffix('.md')}.exec-review.tsv"
        if not is_wi_review_name(name):
            raise _ActionableError(
                Check.MISTAKE.explain(f"--new-wiの開始時のHEADか先頭WIの名前が不正: {oid} {wi}"),
                next_action="--new-wi <開始時のHEADの7文字以上のOID> <先頭WIのファイル名> を指定してください",
            )
        path = str(_plan_locations.working_plans_root() / name)
    _require_writable_exec_review(path)
    return path


def dispatch(args: argparse.Namespace) -> int:
    command = args.review_table_subcommand
    if command == "init":
        return init(_write_target(args))
    if command == "list":
        return list_tables(args.wi)
    if command == "show":
        return show(args.path, args.track, args.format, args.round, row_id=args.row_id, field=args.field)
    if command == "validate":
        if args.for_repair:
            require_repair_decisions(args.path)
            return 0
        return validate(args.path, require_responses=not args.allow_unanswered)
    if command == "add":
        path = _write_target(args)
        items_file = getattr(args, "items_file", None)
        if items_file is not None:
            if any((args.level is not None, args.location_file is not None, args.issue_file is not None)):
                raise _ActionableError(
                    Check.MISTAKE.explain("--items-fileは単数形のlevel・location・issue指定と同時に使えない"),
                    next_action="--items-fileか、--level・--location-file・--issue-fileのどちらか一方を指定する",
                )
            return _add_rows(_path(path), _read_add_items(items_file, args.round, args.track), create=args.path is None)
        location = _required_value(args, "location")
        issue = _required_value(args, "issue")
        _require_issue_text(issue, "--issue-file")
        return add(
            path,
            args.round,
            args.track,
            location,
            mark_issue(issue, args.track, location),
            args.level or "",
            create=args.path is None,
        )
    if command == "recheck":
        _require_writable_exec_review(args.path)
        return recheck(args.path, args.row_id, args.round, args.verdict, _cell_value(args, "issue"))
    if command == "respond":
        _require_writable_exec_review(args.path)
        round_value = args.round or ""
        track = args.track or ""
        location = _cell_value(args, "location")
        issue = _cell_value(args, "issue")
        if args.row_id is not None and any((round_value, track, location, issue)):
            raise _ActionableError(
                Check.MISTAKE.explain("row-idはround・track・location・issueと同時に指定できない"),
                next_action="--row-idか、--round・--track・--location-file・--issue-fileのどちらか一方で行を指定する",
            )
        if args.row_id is None and not any((round_value, track, location, issue)):
            raise _ActionableError(
                Check.MISTAKE.explain("応答する行が指定されていない"),
                next_action="--row-id・--round・--track・--location-file・--issue-fileのいずれかで行を指定する",
            )
        decision = None
        if args.decision is not None or args.decision_file is not None:
            if args.row_id is None:
                raise _ActionableError(
                    Check.MISTAKE.explain("採否の記録には--row-idが必要である"),
                    next_action="--row-idと--decisionを指定する",
                )
            decision = _cell_value(args, "decision")
            if args.decision is not None:
                decision = decision_body(args.decision, decision)
            if args.response_file is None and args.no_response_reason_file is None:
                return record_decision(args.path, args.row_id, decision)
        return respond(
            args.path,
            round_value,
            track,
            location,
            issue,
            _cell_value(args, "response"),
            _cell_value(args, "no_response_reason"),
            args.row_id,
            corrected_decision=decision,
        )
    raise ValueError(Check.MISTAKE.explain(f"未知のreview-tableサブコマンド: {command}"))


def _require_writable_exec_review(raw_path: str) -> None:
    target = _path(raw_path)
    _plan_locations.reject_saved_plans_root_write(target)
    name = target.name
    if _bundle_kinds.PLAN_REVIEW.matches(name) or (name.startswith("dlg-") and _bundle_kinds.EXEC_REVIEW.matches(name)):
        raise _ActionableError(
            Check.MISTAKE.explain("保存済みの旧形式のレビュー指摘管理表は読み取り専用です"),
            next_action="更新には.exec-review.tsvを指定する",
        )
    if not target.exists():
        _plan_locations.reject_recreating_saved_table(target)
        return
    for line_number, (raw_line, _row) in enumerate(_parse_text(_read_table_text(target)), start=1):
        raw_track = _decode_cell(raw_line.rstrip("\r\n").split("\t")[1], line=line_number, column=2)
        if raw_track != "exec-review":
            raise _ActionableError(
                Check.MISTAKE.explain(f"{_row_position(line_number)}の旧いレビューの種類は読み取り専用です: {raw_track}"),
                next_action="更新にはexec-reviewの行だけを持つ.exec-review.tsvを指定する",
            )
