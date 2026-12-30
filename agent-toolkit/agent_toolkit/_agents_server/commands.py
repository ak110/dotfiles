from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime
import json
import os
import pathlib
import shutil
import sys
import time
import unicodedata
from collections.abc import Mapping
from typing import Any, BinaryIO

from agent_toolkit._agents_server import (
    logs_export,
    session_listing,
    tool_arguments,
    tool_commands,
    wait_exit,
)
from agent_toolkit._agents_server.notify import send_notification
from agent_toolkit._atk import help_text as _help
from agent_toolkit._atk import logs_since, outcome, session_record_format
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._common import agents_db, delegated_session, effort_requests, session_state
from agent_toolkit._common.next_action import (
    ActionableError,
    for_error,
    recover_from_failure,
    report,
    with_next_action,
)
from agent_toolkit._common.record_rows import RowHistory
lazy from agent_toolkit._agents_server import agents_wait, runner_client, session_views

_WATCH_INTERVAL_SECONDS = 2.0
_COLUMN_GAP = 2
_MIN_DESCRIPTION_WIDTH = 20
_MIN_NAME_WIDTH = 12
_MAX_ROW_LINES = 2
_ELLIPSIS = "…"
_CLEAR_SCREEN = "\x1b[H\x1b[2J"


def build_parser(parser: argparse.ArgumentParser) -> None:
    sub = _help.add_subcommands(parser, dest="agents_subcommand", required=False, show_help_when_missing=True)
    wait_help = _help.HELP["atk agents wait"]
    wait = _help.add_command(
        sub,
        "wait",
        summary=wait_help["summary"],
        description=_help.with_read_only_result(
            wait_help["description"], non_failure=f"終了コード{wait_exit.WaitExit.TIMEOUT.value}（待機上限）"
        ),
        epilog=f"{wait_exit.help_section()}\n\n{wait_help['epilog']}",
    )
    wait.set_defaults(error_parser=wait)
    wait.add_argument("session_id", nargs="*", help="待機対象か受け取り済みかを確認する担当のID（複数可）。")
    wait.add_argument(
        "--root-session-id",
        help="agents_serverの起動応答が返した待機ルート。環境からルートを解決できない場合に指定する。",
    )
    wait.add_argument(
        "--foreground",
        action="store_true",
        help="Claude CodeのBashの前景で待つ時に付ける。前景の上限（600秒）で打ち切られる前に返るよう、待機上限を最大540秒にする。",
    )
    wait.add_argument("--receipt-file", type=pathlib.Path, help=argparse.SUPPRESS)
    notify = _help.add_command(sub, "notify", **_help.HELP["atk agents notify"])
    notify.set_defaults(error_parser=notify)
    notification_body = notify.add_mutually_exclusive_group(required=True)
    notification_body.add_argument("message", nargs="?", help="委譲元へ送る本文。")
    notification_body.add_argument("--body", help="委譲元へ送る本文。")
    notification_body.add_argument("--body-file", type=pathlib.Path, help="委譲元へ送る本文を保持するUTF-8ファイルの絶対パス。")
    review_unavailable = _help.add_command(sub, "review-unavailable", **_help.HELP["atk agents review-unavailable"])
    review_unavailable.set_defaults(error_parser=review_unavailable)
    review_unavailable.add_argument("--reason", required=True, help="送信前レビュー担当を起動できない具体的な理由。")
    review_unavailable.add_argument(
        "--session-id",
        default=None,
        help="理由を記録する会話のセッションID。省略時は環境変数から現在の会話を解決する。",
    )
    list_ = _help.add_command(sub, "list", **_help.HELP["atk agents list"])
    list_.set_defaults(error_parser=list_)
    list_.add_argument(
        "--include-terminated",
        "--all",
        action="store_true",
        help="未回収結果を持たない終了済みセッションも、会話ごとに終わりが新しい10件まで含める。",
    )
    list_format = list_.add_mutually_exclusive_group()
    list_format.add_argument("--json", action="store_true", help="直近の操作や開始時刻も含む詳しい一覧をJSONで出力する。")
    list_format.add_argument(
        "--watch",
        action="store_true",
        help=f"人が端末で一覧の変化を追跡するため、約{_WATCH_INTERVAL_SECONDS:g}秒ごとに画面を描き替える。Ctrl-Cで終了する。",
    )
    show = _help.add_command(sub, "show", **_help.HELP["atk agents show"])
    show.set_defaults(error_parser=show)
    show.add_argument("session_id", help="表示するセッション識別子。")
    show.add_argument("--delivery-id", help="指定した配送IDの配送結果を`delivery`へ含める。")
    effort = _help.add_command(sub, "effort", **_help.HELP["atk agents effort"])
    effort.set_defaults(error_parser=effort)
    effort.add_argument("direction", choices=("up", "down"), help="推論量を1段上げるか下げる。")
    effort.add_argument("session_id", nargs="?", help="直接の子のID。省略時は自身。")
    tool_commands.build_parsers(sub)
    logs = _help.add_command(sub, "logs", **_help.HELP["atk agents logs"])
    logs.set_defaults(error_parser=logs)
    logs.add_argument(
        "session_id",
        nargs="?",
        help="記録を表示するセッション識別子。担当のID（a2-で始まる）では、交代の前の会話も古い順に出す。",
    )
    scope = logs.add_mutually_exclusive_group()
    scope.add_argument("--all", dest="all_sessions", action="store_true", help="全プロジェクトの記録を選ぶ。")
    scope.add_argument("--project-dir", type=pathlib.Path, help="指定した作業ディレクトリの記録を選ぶ。")
    logs.add_argument(
        "--since",
        type=logs_since.parse_since,
        metavar="TIME",
        help="単一セッションのtext標準出力で、指定時刻より後の記録のみ表示する。"
        "秒と時差を含めて指定（例: 2026-12-19T09:00:00+09:00）。"
        "同時刻・時刻不明の記録は対象外。--followの追記にも適用する。",
    )
    logs.add_argument(
        "--until",
        type=logs_since.parse_since,
        metavar="TIME",
        help="単一セッションのtext標準出力で、指定時刻までの記録のみ表示する。指定の形は--sinceと同じ。時刻不明の記録は対象外。",
    )
    logs.add_argument("--latest", type=int, help="一括対象を開始日時の新しい順にN件へ限る。")
    logs.add_argument("--format", choices=("text", "markdown"), default="text", help="出力形式。省略時はtextで出力する。")
    logs.add_argument("--output-dir", type=pathlib.Path, help="記録を1件1ファイルで保存するディレクトリ。")
    logs.add_argument("--include-thinking", action="store_true", help="markdownへ思考ブロックを含める。")
    logs.add_argument("--include-subagents", action="store_true", help="markdownのメイン記録へサブエージェントを含める。")
    logs.add_argument("--no-tool-details", action="store_true", help="markdownのツール呼び出しを1行へ簡略化する。")
    logs.add_argument(
        "--follow", action="store_true", help="最新の会話だけを対象に、新着の記録を表示し続ける。Ctrl-Cで終了する。"
    )
    logs_detail = logs.add_mutually_exclusive_group()
    logs_detail.add_argument(
        "--responses",
        action="store_true",
        help="単一セッションのtext標準出力で、エージェントの応答だけを全文で表示する。"
        "届いた伝言・スキルの本文・ツールの操作と結果は出さない。",
    )
    logs_detail.add_argument(
        "--verbose",
        action="store_true",
        help="text表示でツール呼び出し・ツール結果・思考を含む全イベントを全文で表示する。省略時は会話の流れを要約する。",
    )


def _dump(payload: Any, environment: Mapping[str, str]) -> str:
    if is_agent_environment(environment):
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(payload, ensure_ascii=False, indent=2)


def dispatch(args: argparse.Namespace, *, environment: Mapping[str, str] | None = None) -> int:
    if args.agents_subcommand not in tool_commands.TOOLS and (broken := tool_arguments.check_text(vars(args), ())) is not None:
        args.error_parser.error(broken)
    try:
        if args.agents_subcommand == "wait":
            args.session_id = [tool_commands.expand_agent_id(target) for target in args.session_id]
        elif args.agents_subcommand in {"show", "logs", "effort"} and args.session_id is not None:
            args.session_id = tool_commands.expand_agent_id(args.session_id)
    except ActionableError as error:
        outcome.report_failure(str(error), next_action=error.next_action)
        return 1 if args.agents_subcommand == "effort" else 2
    if args.agents_subcommand == "wait":
        return agents_wait.wait_for_result(
            environment=environment,
            root_session_id=args.root_session_id,
            receipt=args.receipt_file,
            requested_ids=args.session_id,
            foreground=args.foreground,
        )
    if args.agents_subcommand == "notify":
        body = args.body if args.message is None else args.message
        if args.body_file is not None:
            if not args.body_file.is_absolute():
                args.error_parser.error(with_next_action("--body-fileが絶対パスではない", "--body-fileには絶対パスを指定する"))
            try:
                with args.body_file.open(encoding="utf-8", newline="") as stream:
                    body = stream.read()
            except (OSError, UnicodeError) as error:
                args.error_parser.error(
                    with_next_action(f"--body-fileをUTF-8で読めません: {error}", "UTF-8で保存した本文ファイルを指定する")
                )
        assert body is not None
        return send_notification(body, environment=environment)
    env = os.environ if environment is None else environment
    if args.agents_subcommand == "review-unavailable":
        reason = (args.reason or "").strip()
        if not reason:
            args.error_parser.error(with_next_action("--reasonには空でない理由を指定する", "--reasonに起動不能の理由を書く"))
        target_session = (args.session_id or "").strip() or delegated_session.current_conversation_session_id(env)
        if not target_session:
            outcome.report_failure(
                "理由を記録する会話のセッションIDを環境から解決できない",
                next_action="--session-id <会話ID> を指定して再実行する",
            )
            return 1
        session_state.update_state(
            target_session,
            lambda state: {**state, "ask_user_review_unavailable_reason": reason},
        )
        outcome.report_success(f"次の1回の対話確認について送信前レビュー起動不能の理由を記録した: {reason}")
        return 0
    if args.agents_subcommand in tool_commands.TOOLS:
        return tool_commands.dispatch(args, env)
    if args.agents_subcommand == "effort":
        try:
            agent_id = runner_client.effort_target(args.session_id, env)
            response = (
                effort_requests.request(args.direction, args.session_id, env)
                if agent_id is None
                else asyncio.run(runner_client.change_effort(agent_id, args.direction, env))
            )
        except (OSError, ValueError, TimeoutError) as error:
            outcome.report_failure(
                str(error),
                next_action=for_error(
                    error,
                    known=recover_from_failure(
                        component="effortの変更",
                        evidence="診断と対象セッションの状態",
                        first_step="`atk agents show`で対象と設定済みのeffortを確認してください",
                        retry="二重実行を防ぐため応答を失っただけなら再発行せず、未適用を確認できた場合だけ再試行してください",
                    ),
                ),
            )
            return 1
        print(_dump(response, env))
        return 1 if response.get("error") else 0
    if args.agents_subcommand == "show":
        args.session_id = agents_db.seat(args.session_id) or args.session_id
    viewer = session_views.viewer(env)
    if args.agents_subcommand == "list":
        human = not (args.json or is_agent_environment(env))
        if args.watch:
            if not human:
                args.error_parser.error(
                    with_next_action(
                        "--watchは人が端末で一覧の変化を追跡するための表示で、エージェント環境では使えない",
                        "--watchを外した`atk agents list`で一覧を1回取得する",
                    )
                )
            if not sys.stdout.isatty():
                args.error_parser.error(
                    with_next_action(
                        "--watchは端末へ出力する場合だけ使える",
                        "端末で実行するか、--watchを外した`atk agents list`で一覧を1回取得する",
                    )
                )
            return _watch_list(viewer, include_terminated=args.include_terminated)
        if human:
            print(_human_list(viewer, include_terminated=args.include_terminated, now=datetime.datetime.now(datetime.UTC)))
        else:
            groups, omitted = session_listing.limit_ended(
                session_views.groups(viewer, human=False, include_terminated=args.include_terminated)
            )
            print(_dump(session_views.listing(groups, omitted, compact=not args.json), env))
        return 0
    if args.agents_subcommand == "logs":
        selected = sum((args.session_id is not None, args.all_sessions, args.project_dir is not None))
        if selected != 1:
            args.error_parser.error(
                with_next_action("記録の対象が1つに定まらない", "session_id、--all、--project-dirのいずれか1つを指定する")
            )
        if args.latest is not None and (args.latest < 1 or args.session_id is not None):
            args.error_parser.error(
                with_next_action("--latestの指定が不正", "--latestには一括対象（--allか--project-dir）と1以上の件数を指定する")
            )
        for option, given, example in (
            ("--since", args.since is not None, "--since <時刻>"),
            ("--until", args.until is not None, "--until <時刻>"),
            ("--responses", args.responses, "--responses"),
        ):
            if given and (args.session_id is None or args.format != "text" or args.output_dir is not None):
                args.error_parser.error(
                    with_next_action(f"{option}は単一セッションのtext標準出力用", f"atk agents logs <ID> {example}を指定する")
                )
        if args.follow and args.until is not None:
            args.error_parser.error(with_next_action("--untilは--followと併用できない", "--untilか--followを外して再実行する"))
        if args.follow and (args.session_id is None or args.format != "text" or args.output_dir is not None):
            args.error_parser.error(
                with_next_action(
                    "--followは単一セッションのtext標準出力でだけ指定できる",
                    "session_idを1つ指定し、--format markdownと--output-dirを外して再実行する",
                )
            )
        if args.verbose and args.format != "text":
            args.error_parser.error(
                with_next_action("--verboseはtext形式でだけ使える", "--verboseを外すか、--format markdownを外して再実行する")
            )
        if args.format == "text" and (args.include_thinking or args.include_subagents or args.no_tool_details):
            args.error_parser.error(
                with_next_action(
                    "内容の制御オプションはtext形式では使えない", "内容の制御オプションには--format markdownを指定する"
                )
            )
        if args.session_id is not None and args.format == "text" and args.output_dir is None:
            return _show_logs(
                args.session_id,
                follow=args.follow,
                view=logs_export.TextView(verbose=args.verbose, responses=args.responses, since=args.since, until=args.until),
            )
        return logs_export.export_logs(
            session_id=args.session_id,
            project_dir=args.project_dir,
            latest=args.latest,
            output_format=args.format,
            output_dir=args.output_dir,
            include_thinking=args.include_thinking,
            include_subagents=args.include_subagents,
            tool_details=not args.no_tool_details,
            verbose=args.verbose,
        )
    try:
        public = session_views.details(
            viewer, args.session_id, delivery_id=getattr(args, "delivery_id", None), human=not is_agent_environment(env)
        )
    except ActionableError as error:
        outcome.report_failure(str(error), next_action=error.next_action)
        return 2
    print(_dump(public, env))
    return 0


def _human_list(
    viewer: session_views.Viewer, *, include_terminated: bool, now: datetime.datetime, height: int | None = None
) -> str:
    groups, omitted = session_listing.limit_ended(
        session_views.groups(viewer, human=True, include_terminated=include_terminated)
    )
    columns = shutil.get_terminal_size().columns
    while True:
        tree = _human_tree(groups, columns=columns, now=now, restrict_roots=True)
        note = _released_note(groups, omitted)
        excess = 0 if height is None else len(tree.splitlines()) + _line_count(note, columns) - height
        groups, dropped = session_listing.drop_oldest_ended(groups, -(-excess // _MAX_ROW_LINES))
        if not dropped:
            return f"{tree}\n{note}" if note else tree
        omitted += dropped


def _released_note(groups: session_listing.Groups, omitted: int) -> str:
    if omitted:
        return f"終了が古い担当{omitted}件を省いた。{session_listing.ENDED_OMITTED_NEXT_ACTION}"
    if any("released" in row for _, sessions in groups for row in sessions):
        return "解放済みの委譲先は、`atk agents send-message`で同じ会話を継続できる"
    return ""


def _line_count(text: str, columns: int) -> int:
    return -(-_display_width(text) // max(columns, 1))


def _watch_list(viewer: session_views.Viewer, *, include_terminated: bool) -> int:
    command = "atk agents list --include-terminated" if include_terminated else "atk agents list"
    try:
        while True:
            now = datetime.datetime.now(datetime.UTC)
            header = f"{_WATCH_INTERVAL_SECONDS:g}秒ごとに更新: {command}  {now.astimezone():%H:%M:%S}  Ctrl-Cで終了"
            size = shutil.get_terminal_size()
            blank_line = cursor_line = 1
            height = size.lines - _line_count(header, size.columns) - blank_line - cursor_line
            body = _human_list(viewer, include_terminated=include_terminated, now=now, height=height)
            sys.stdout.write(f"{_CLEAR_SCREEN}{header}\n\n{body}\n")
            sys.stdout.flush()
            time.sleep(_WATCH_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        sys.stdout.write("\n")
        return 0


def _human_tree(groups: session_listing.Groups, *, columns: int, now: datetime.datetime, restrict_roots: bool = False) -> str:
    rows = session_listing.tree_rows(groups, restrict_roots=restrict_roots)
    if not rows:
        return "セッションはありません"
    session_rows = [row for row in rows if isinstance(row, tuple)]
    if not session_rows:
        return "\n".join(str(row) for row in rows)
    left_width = max(_display_width(left) for left, _ in session_rows)
    names = {id(session): session_listing.session_name(session) for _, session in session_rows}
    available = columns - left_width - _COLUMN_GAP
    parts = {id(session): session_listing.status_parts(session, now) for _, session in session_rows}
    shared = available - max(_display_width(right_text) for _, right_text in parts.values()) - 2 * _COLUMN_GAP
    name_width = min(
        max(_display_width(name) for name in names.values()),
        max(shared - _MIN_DESCRIPTION_WIDTH, min(shared, _MIN_NAME_WIDTH), 0),
    )
    lines: list[str] = []
    for row in rows:
        if isinstance(row, str):
            lines.append(row)
            continue
        left, session = row
        description, right_text = parts[id(session)]
        if shared < _MIN_NAME_WIDTH:
            name = _truncate(names[id(session)], columns - _display_width(left) - _COLUMN_GAP)
            branch = left.removesuffix(session["session_id"]).replace("├─", "│ ").replace("└─", "  ")
            detail = _status_line("", description, right_text, columns - _display_width(branch), 0)
            lines += [f"{left}{' ' * _COLUMN_GAP}{name}".rstrip(), f"{branch}{detail}"]
            continue
        status = _status_line(names[id(session)], description, right_text, available, name_width)
        if not status:
            lines.append(left)
            continue
        padding = " " * (left_width - _display_width(left) + _COLUMN_GAP)
        lines.append(f"{left}{padding}{status}")
    return "\n".join(lines)


def _status_line(name: str, description: str, right_text: str, width: int, name_width: int) -> str:
    if width <= 0:
        return ""
    fitted_name = _truncate(name, name_width)
    padded_name = fitted_name + " " * (name_width - _display_width(fitted_name))
    reserved = _display_width(padded_name) + (_COLUMN_GAP + _display_width(right_text) if right_text else 0)
    if description:
        reserved += _COLUMN_GAP
    fitted_description = _truncate(description, width - reserved)
    left = (" " * _COLUMN_GAP).join(part for part in (padded_name, fitted_description) if part)
    if right_text:
        gap = max(width - _display_width(left) - _display_width(right_text), _COLUMN_GAP if left else 0)
        line = f"{left}{' ' * gap}{right_text}"
    else:
        line = left
    return _truncate(line.rstrip(), width)


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text)


def _truncate(text: str, budget: int) -> str:
    if budget <= 0:
        return ""
    if _display_width(text) <= budget:
        return text
    kept: list[str] = []
    used = 0
    for char in text:
        char_width = _display_width(char)
        if used + char_width > budget - _display_width(_ELLIPSIS):
            break
        kept.append(char)
        used += char_width
    return "".join(kept) + _ELLIPSIS


def _show_logs(session_id: str, *, follow: bool, view: logs_export.TextView) -> int:
    conversations = logs_export.conversations_of(agents_db.current_conversation(session_id) if follow else session_id)
    if not conversations:
        return 2
    shown: str | None = None
    for conversation in conversations:
        printed = _show_conversation(conversation, shown, follow=follow, view=view)
        if printed is None:
            return 2
        if printed:
            shown = conversation.session_id
    return 0


def _show_conversation(
    conversation: logs_export.Conversation,
    shown: str | None,
    *,
    follow: bool,
    view: logs_export.TextView,
) -> bool | None:
    session_id = conversation.session_id
    printed = False
    try:
        with contextlib.ExitStack() as stack:
            readers = [_LogReader(path) for path in conversation.record.paths]
            while True:
                for reader in readers:
                    try:
                        records, broken = reader.read(stack if follow else None)
                    except OSError as error:
                        outcome.report_failure(
                            f"セッションの記録を読めません: {session_id}: {error}",
                            next_action=logs_export.UNREADABLE_RECORD_NEXT_ACTION,
                        )
                        return None
                    if broken:
                        report(f"解析できない行: {broken}: {reader.path}", next_action=logs_export.BROKEN_LINES_NEXT_ACTION)
                    if not records:
                        continue
                    for item in logs_export.text_items(conversation.record.engine, records, reader.path, view):
                        if shown is not None and not printed:
                            print(f"{logs_export.replaced_line(shown, session_id)}\n")
                        print(f"{item}\n", flush=True)
                        printed = True
                if not follow:
                    break
                time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    return printed


class _LogReader:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self.stream: BinaryIO | None = None
        self.pending = b""
        self.history = RowHistory()

    def read(self, follow: contextlib.ExitStack | None) -> tuple[list[dict[str, Any]], int]:
        if follow is None:
            with self.path.open("rb") as stream:
                complete, _ = session_record_format.split_unfinished_line(stream.read())
        else:
            if self.stream is None:
                self.stream = follow.enter_context(self.path.open("rb"))
            if not (data := self.stream.read()):
                return [], 0
            complete, _, self.pending = (self.pending + data).rpartition(b"\n")
        return session_record_format.parse_records(complete, history=self.history)
