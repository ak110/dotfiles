from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import pathlib
import shutil
import sys
import time
import unicodedata
from collections.abc import Mapping
from typing import Any, cast

from agent_toolkit._agents_server import (
    context_usage,
    delivery_records,
    logs_export,
    logs_since,
    record_paths,
    result_projection,
    session_listing,
    shared_layout,
    shared_roots,
    state,
    tool_commands,
    wait_exit,
)
from agent_toolkit._agents_server.notify import send_notification
from agent_toolkit._atk import help_text as _help
from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._common import agents_db, delegated_session, effort_requests, session_registry
from agent_toolkit._common.next_action import recover_from_failure, report, report_failure, with_next_action
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import agents_wait, delegation_ownership, runner_client

_WATCH_INTERVAL_SECONDS = 2.0
"""`atk agents list --watch`が一覧を描き替える間隔（秒）。"""
_COLUMN_GAP = 2
"""一覧の列の間に置く最小の空白数。statusLineの行と同じ値にする。"""
_MIN_DESCRIPTION_WIDTH = 20
"""狭い端末でも行動・進捗の欄へ残す表示幅。名前の欄はこの幅を残すよう先に短くする。"""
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
    wait.add_argument(
        "--root-session-id",
        help="agents_serverの起動応答が返した待機ルート。環境からルートを解決できない場合に指定する。",
    )
    notify = _help.add_command(sub, "notify", **_help.HELP["atk agents notify"])
    notify.set_defaults(error_parser=notify)
    notification_body = notify.add_mutually_exclusive_group(required=True)
    notification_body.add_argument("--body", help="委譲元へ送る本文。")
    notification_body.add_argument("--body-file", type=pathlib.Path, help="委譲元へ送る本文を保持するUTF-8ファイルの絶対パス。")
    list_ = _help.add_command(sub, "list", **_help.HELP["atk agents list"])
    list_.set_defaults(error_parser=list_)
    list_.add_argument("--include-terminated", action="store_true", help="未回収結果を持たない終了済みsessionも含める。")
    list_format = list_.add_mutually_exclusive_group()
    list_format.add_argument("--json", action="store_true", help="エージェント環境でなくてもJSONで出力する。")
    list_format.add_argument(
        "--watch",
        action="store_true",
        help=f"人が端末で一覧の変化を追跡するため、約{_WATCH_INTERVAL_SECONDS:g}秒ごとに画面を描き替える。Ctrl-Cで終了する。",
    )
    show = _help.add_command(sub, "show", **_help.HELP["atk agents show"])
    show.add_argument("session_id", help="表示するsession識別子。")
    show.add_argument("--delivery-id", help="指定した配送IDの配送結果を`delivery`へ含める。")
    effort = _help.add_command(sub, "effort", **_help.HELP["atk agents effort"])
    effort.add_argument("direction", choices=("up", "down"), help="推論量を1段上げるか下げる。")
    effort.add_argument("session_id", nargs="?", help="直接の子のID。省略時は自身。")
    tool_commands.build_parsers(sub)
    logs = _help.add_command(sub, "logs", **_help.HELP["atk agents logs"])
    logs.set_defaults(error_parser=logs)
    logs.add_argument("session_id", nargs="?", help="単一の記録を表示するsession識別子。")
    scope = logs.add_mutually_exclusive_group()
    scope.add_argument("--all", dest="all_sessions", action="store_true", help="全プロジェクトの記録を選ぶ。")
    scope.add_argument("--project-dir", type=pathlib.Path, help="指定した作業ディレクトリの記録を選ぶ。")
    logs.add_argument(
        "--since",
        type=logs_since.parse_since,
        metavar="TIME",
        help="単一sessionのtext標準出力で、指定時刻より後の記録のみ表示する。"
        "秒と時差を含めて指定（例: 2026-12-19T09:00:00+09:00）。"
        "同時刻・時刻不明の記録は対象外。--followの追記にも適用する。",
    )
    logs.add_argument("--latest", type=int, help="一括対象を開始日時の新しい順にN件へ限る。")
    logs.add_argument("--format", choices=("text", "markdown"), default="text", help="出力形式。省略時はtextで出力する。")
    logs.add_argument("--output-dir", type=pathlib.Path, help="記録を1件1ファイルで保存するディレクトリ。")
    logs.add_argument("--include-thinking", action="store_true", help="markdownへ思考ブロックを含める。")
    logs.add_argument("--include-subagents", action="store_true", help="markdownのメイン記録へサブエージェントを含める。")
    logs.add_argument("--no-tool-details", action="store_true", help="markdownのツール呼び出しを1行へ簡略化する。")
    logs.add_argument("--follow", action="store_true", help="新着の記録を表示し続ける。Ctrl-Cで終了する。")
    logs.add_argument(
        "--verbose",
        action="store_true",
        help="text表示でツール呼び出し・ツール結果・思考を含む全イベントを全文で表示する。省略時は会話の流れを要約する。",
    )


def _dump(payload: Any, environment: Mapping[str, str]) -> str:
    """エージェント環境では区切り文字だけの1行、人間が読む環境では字下げしたJSONを返す。

    エージェント環境では出力量がそのままトークン消費になるため空白を含めず、
    人間が端末で読む環境では字下げした形にする。値そのものはいずれでも変えない。
    """
    if is_agent_environment(environment):
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(payload, ensure_ascii=False, indent=2)


def dispatch(args: argparse.Namespace, *, environment: Mapping[str, str] | None = None) -> int:
    if args.agents_subcommand == "wait":
        return agents_wait.wait_for_result(environment=environment, root_session_id=args.root_session_id)
    if args.agents_subcommand == "notify":
        body = args.body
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
        return send_notification(body)
    env = os.environ if environment is None else environment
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
            report_failure(
                str(error),
                next_action=recover_from_failure(
                    component="effortの変更",
                    evidence="診断と対象sessionの状態",
                    first_step="`atk agents show`で対象と設定済みのeffortを確認してください",
                    retry="二重実行を防ぐため応答を失っただけなら再発行せず、未適用を確認できた場合だけ再試行してください",
                ),
            )
            return 1
        print(_dump(response, env))
        return 1 if response.get("error") else 0
    if args.agents_subcommand == "show":
        args.session_id = agents_db.seat(args.session_id) or args.session_id
    root_resolution = shared_roots.resolve_conversation_root(env)
    root_session_id = None if root_resolution is None else root_resolution.root_session_id
    logical_owner = (
        delegated_session.current_conversation_session_id(env)
        or env.get("AGENT_TOOLKIT_STATUS_HOST_SESSION")
        or (root_resolution.current_session_id if root_resolution is not None else None)
    )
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
            return _watch_list(include_terminated=args.include_terminated)
        groups = session_listing.list_groups(
            human=human,
            root_session_id=root_session_id,
            include_terminated=args.include_terminated,
            logical_owner=logical_owner,
        )
        omitted = 0
        if args.include_terminated:
            groups, omitted = session_listing.with_released(groups)
        if (
            not human
            and not any(sessions for _, sessions in groups)
            and root_resolution is not None
            and not root_resolution.mapping_confirmed
        ):
            reason, next_action = shared_roots.unconfirmed_root_recovery(root_resolution, "atk agents list")
            report_failure(reason, next_action=next_action)
            return 4
        if human:
            print(_human_tree(groups, columns=shutil.get_terminal_size().columns, now=datetime.datetime.now(datetime.UTC)))
            if omitted:
                print(f"解放が古い委譲先{omitted}件を省いた。{session_listing.RELEASED_OMITTED_NEXT_ACTION}")
        else:
            listing: dict[str, Any] = {"sessions": [_public_session(session) for _, sessions in groups for session in sessions]}
            if omitted:
                listing["released_omitted"] = {"count": omitted, "next_action": session_listing.RELEASED_OMITTED_NEXT_ACTION}
            print(_dump(listing, env))
        return 0
    if args.agents_subcommand == "logs":
        if agents_db.is_agent_id(args.session_id):
            args.session_id = (agents_db.read(args.session_id) or {}).get("conversation_id") or args.session_id
        selected = sum((args.session_id is not None, args.all_sessions, args.project_dir is not None))
        if selected != 1:
            args.error_parser.error(
                with_next_action("記録の対象が1つに定まらない", "session_id、--all、--project-dirのいずれか1つを指定する")
            )
        if args.latest is not None and (args.latest < 1 or args.session_id is not None):
            args.error_parser.error(
                with_next_action("--latestの指定が不正", "--latestには一括対象（--allか--project-dir）と1以上の件数を指定する")
            )
        if args.since is not None and (args.session_id is None or args.format != "text" or args.output_dir is not None):
            args.error_parser.error(
                with_next_action("--sinceは単一sessionのtext標準出力用", "atk agents logs <ID> --since <時刻>を指定する")
            )
        if args.follow and (args.session_id is None or args.format != "text" or args.output_dir is not None):
            args.error_parser.error(
                with_next_action(
                    "--followは単一sessionのtext標準出力でだけ指定できる",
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
            return _show_logs(args.session_id, follow=args.follow, verbose=args.verbose, since=args.since)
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
    transfer = delegation_ownership.lookup(args.session_id) if logical_owner is not None else None
    if transfer is not None and transfer.owner != logical_owner:
        error = delegation_ownership.transferred_error(args.session_id, transfer.owner)
        report_failure(str(error), next_action=error.next_action)
        return 2
    if transfer is not None:
        selected = session_listing.transferred_session(transfer)
    else:
        selected = _show_session(args.session_id, root_session_id)
    if selected is None:
        report_failure(
            Check.MISTAKE.explain(f"unknown session: {args.session_id}"),
            next_action=(
                "`atk agents list --include-terminated`で保持中のsession_idを確かめる。"
                "結果が必要なら`atk agents wait`を試し、無ければ検証済みの状態から新規に起動する"
            ),
        )
        return 2
    public = _public_session(selected, detailed=True, human=not is_agent_environment(env))
    interrupted_turns = _registry_interrupted_turns(args.session_id)
    if interrupted_turns:
        public["interrupted_turns"] = interrupted_turns
    if getattr(args, "delivery_id", None):
        if agents_db.is_agent_id(args.session_id):
            public["delivery"] = runner_client.delivery(args.session_id, args.delivery_id)
        else:
            delivery_root = (
                transfer.source_root
                if transfer is not None
                else (root_session_id or shared_roots.find_root_session_id_for_session(args.session_id))
            )
            public["delivery"] = delivery_records.DeliveryRecords.under(delivery_root, None).lookup(
                args.session_id, args.delivery_id
            )
    print(_dump(public, env))
    return 0


def _public_session(session: Mapping[str, Any], *, detailed: bool = False, human: bool = False) -> dict[str, Any]:
    fields = (
        "session_id",
        "status",
        "label",
        "engine",
        "model",
        "effort",
        "last_action",
        "result_available",
        "created_at",
        "started_at",
        "seconds_since_activity",
        "api_error",
        "quota_failure",
        "released",
    )
    if detailed:
        fields += ("cwd", "model_type", "launch_kind", "prompt", "progress", "agent_message", "turn_start", "turn_id_known")
        fields += ("result_held",)
    result = {key: session[key] for key in fields if key in session}
    if idle := session_listing.idle_status(session):
        result["display_status"] = idle
    if detailed:
        preference = session.get("launch_preference")
        result["launch_preference"] = preference if isinstance(preference, dict) else {"reason": "unknown"}
    if human:
        result.update(context_usage.fields(session.get("context_tokens"), session.get("context_window")))
    if detailed:
        result.update(state.fast_mode_fields(session.get("engine"), session.get("fast_mode")))
    if isinstance(result.get("api_error"), dict):
        result["api_error"] = {
            key: result["api_error"][key] for key in result_projection.API_ERROR_PUBLIC_KEYS if key in result["api_error"]
        }
    if (detailed or session.get("status") == "interrupted") and session.get("error"):
        result["error"] = result_projection.refresh_error_diagnostics(session["error"])
    if detailed:
        result.update((key, session[key]) for key in _OWNER_LOST_FIELDS if key in session)
    return result


_OWNER_LOST_FIELDS = ("ownership", "recorded_processes", "owner_root_session_id", "stranded_notice_count", "next_action")
"""所有サーバーを失った実行中のsessionだけが持つ診断と案内の項目。"""


def _registry_interrupted_turns(session_id: str) -> list[result_projection.InterruptedTurn]:
    if not shared_layout.valid_session_id(session_id):
        return []
    return result_projection.interrupted_turns_projection(session_registry.resolve(session_id).interrupted_turns)


def _watch_list(*, include_terminated: bool) -> int:
    command = "atk agents list --include-terminated" if include_terminated else "atk agents list"
    try:
        while True:
            now = datetime.datetime.now(datetime.UTC)
            groups = session_listing.list_groups(human=True, root_session_id=None, include_terminated=include_terminated)
            columns = shutil.get_terminal_size().columns
            header = f"{_WATCH_INTERVAL_SECONDS:g}秒ごとに更新: {command}  {now.astimezone():%H:%M:%S}  Ctrl-Cで終了"
            sys.stdout.write(f"{_CLEAR_SCREEN}{header}\n\n{_human_tree(groups, columns=columns, now=now)}\n")
            sys.stdout.flush()
            time.sleep(_WATCH_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        sys.stdout.write("\n")
        return 0


def _human_tree(groups: session_listing.Groups, *, columns: int, now: datetime.datetime) -> str:
    """ルートと委譲先の関係を端末で選択しやすいツリーにし、session IDの右側へstatusLine相当の状況を並べる。

    session IDは端末幅によらず省略しない。右側の状況は端末幅に収まるよう、行動・進捗の欄へ
    `_MIN_DESCRIPTION_WIDTH`を残すまで名前の欄を先に短くし、残りを説明の切り詰めで合わせる。
    表示対象の選別は`session_listing.list_groups`で行い、生存rootは委譲先がなくても見出しを残す。 pyfltr: allow-comment
    """
    rows = session_listing.tree_rows(groups)
    if not rows:
        return "sessionはありません"
    session_rows = [row for row in rows if isinstance(row, tuple)]
    if not session_rows:
        return "\n".join(str(row) for row in rows)
    left_width = max(_display_width(left) for left, _ in session_rows)
    names = {id(session): session_listing.session_name(session) for _, session in session_rows}
    parts = {id(session): session_listing.status_parts(session, now) for _, session in session_rows}
    available = columns - left_width - _COLUMN_GAP
    right_width = max(_display_width(right_text) for _, right_text in parts.values())

    shared = available - right_width - 2 * _COLUMN_GAP
    name_width = min(
        max(_display_width(name) for name in names.values()),
        max(shared - _MIN_DESCRIPTION_WIDTH, shared // 3, 0),
    )
    lines: list[str] = []
    for row in rows:
        if isinstance(row, str):
            lines.append(row)
            continue
        left, session = row
        description, right_text = parts[id(session)]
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


def _show_logs(session_id: str, *, follow: bool, verbose: bool, since: logs_since.Instant | None) -> int:
    selected = record_paths.find_session_record(session_id)
    if selected is None:
        report_failure(f"sessionの記録が見つかりません: {session_id}", next_action=logs_export.MISSING_RECORD_NEXT_ACTION)
        return 2

    engine, path = selected.engine, selected.paths[0]
    try:
        with path.open(encoding="utf-8") as stream:
            pending = ""
            while True:
                data = stream.read()
                if data:
                    pending += data
                    complete, separator, remainder = pending.rpartition("\n")
                    if separator:
                        records, broken = session_record_format.parse_records(complete)
                        for item in logs_export.text_items(engine, records, verbose=verbose, since=since):
                            print(f"{item}\n", flush=True)
                        if broken:
                            report(f"解析できない行: {broken}", next_action=logs_export.BROKEN_LINES_NEXT_ACTION)
                        pending = remainder
                if not follow:
                    break
                time.sleep(0.2)
    except (OSError, UnicodeError) as error:
        report_failure(
            f"sessionの記録を読めません: {session_id}: {error}", next_action=logs_export.UNREADABLE_RECORD_NEXT_ACTION
        )
        return 2
    except KeyboardInterrupt:
        pass
    return 0


def _show_session(session_id: str, root: str | None) -> session_listing.ListingRow | None:
    if agents_db.is_agent_id(session_id):
        if (row := agents_db.read(session_id)) is not None:
            session_listing.add_output_activity(row)
        return cast("session_listing.ListingRow | None", row)
    selected = (
        next((row for row in session_listing.load_sessions(root) if row["session_id"] == session_id), None)
        if root is not None
        else None
    )
    if selected is None:
        resolved = shared_roots.find_root_session_id_for_session(session_id)
        if resolved is not None and resolved != root:
            root = resolved
            selected = next((row for row in session_listing.load_sessions(root) if row["session_id"] == session_id), None)
    if selected is None and root is not None:
        selected = session_listing.retained_session(root, session_id)
    return selected if selected is not None else session_listing.registry_session(session_id, root)
