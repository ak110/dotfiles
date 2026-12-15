"""`atk wi glatasks` サブコマンド。GLATasksの対象リストの未着手タスク照会と状態更新を行う。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import json
import sys

from agent_toolkit._atk import glatasks
from agent_toolkit._atk import help_text as _atk_help
from agent_toolkit._atk import outcome as _outcome


def build_parser(parser: argparse.ArgumentParser) -> None:
    subparsers = _atk_help.add_subcommands(
        parser,
        dest="glatasks_subcommand",
        required=False,
        show_help_when_missing=True,
    )

    check = _atk_help.add_command(subparsers, "check", **_atk_help.HELP["atk wi glatasks check"])
    check.add_argument("--json", action="store_true", dest="as_json", help="結果をJSONで出力する。")

    update = _atk_help.add_command(subparsers, "update", **_atk_help.HELP["atk wi glatasks update"])
    update.add_argument("--list-id", type=int, required=True, help="対象リストのID。")
    update.add_argument("--task-id", type=int, required=True, help="更新するタスクのID。")
    update.add_argument(
        "--status",
        required=True,
        choices=sorted(glatasks.VALID_TASK_STATUSES),
        help="更新後のタスク状態（開始時はrunning、AWI化完了時はcompleted）。",
    )
    update.add_argument(
        "--append-note",
        default=None,
        help="タスク本文の末尾へ追記する1行（例: AWI: 20261216-090000-001.md）。既に含まれていれば追記しない。",
    )


def _cmd_check(as_json: bool) -> int:
    url, list_name = glatasks.configured_settings()
    if not url or not list_name:
        payload = {"status": "unconfigured", "url": url, "list_name": list_name, "count": 0, "tasks": []}
        if as_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print("GLATasks連携は未設定です（glatasks_urlとglatasks_list_nameを設定してください）。")
        return 0
    try:
        result = glatasks.list_active_tasks(url, list_name)
    except glatasks.GlatasksAuthError as error:
        payload = {"status": "auth_required", "url": url, "list_name": list_name, "error": str(error), "tasks": []}
        if as_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            _outcome.report_failure(str(error), next_action="atk serveの設定画面からGLATasksと再連携する")
        return 2
    except glatasks.GlatasksError as error:
        payload = {"status": "error", "url": url, "list_name": list_name, "error": str(error), "tasks": []}
        if as_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            _outcome.report_failure(str(error), next_action="GLATasksのURL・リスト名と接続を確認して再実行する")
        return 1

    payload = {"status": "ok", "url": url, **result}
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    elif not result["tasks"]:
        print(f"GLATasks「{list_name}」に未着手タスクはありません。")
    else:
        print(f"GLATasks「{list_name}」(list_id={result['list_id']}): 未着手タスク {result['count']}件")
        for task in result["tasks"]:
            title = task["text"].splitlines()[0] if task["text"] else "(空)"
            print(f"  - [{task['id']}] {title}")
    return 0


def _cmd_update(list_id: int, task_id: int, status: str, append_note: str | None) -> int:
    url, _ = glatasks.configured_settings()
    if not url:
        _outcome.report_failure("glatasks_urlが設定されていません", next_action="atk config set glatasks_url <URL>で設定する")
        return 1
    try:
        glatasks.update_task_status(url, list_id, task_id, status=status, append_note=append_note)
    except glatasks.GlatasksAuthError as error:
        _outcome.report_failure(str(error), next_action="atk serveの設定画面からGLATasksと再連携する")
        return 2
    except glatasks.GlatasksError as error:
        _outcome.report_failure(str(error), next_action="GLATasksの接続とタスクIDを確認して再実行する")
        return 1
    _outcome.report_success(f"GLATasksタスク {task_id} の状態を {status} に更新した")
    return 0


def dispatch(args: argparse.Namespace) -> None:
    if args.glatasks_subcommand == "check":
        code = _cmd_check(bool(getattr(args, "as_json", False)))
    elif args.glatasks_subcommand == "update":
        code = _cmd_update(args.list_id, args.task_id, args.status, getattr(args, "append_note", None))
    else:
        _outcome.report_failure(
            f"未知のglatasksサブコマンド: {args.glatasks_subcommand}",
            next_action="atk wi glatasks --helpで利用できるサブコマンドを確認する",
        )
        code = 2
    if code != 0:
        sys.exit(code)
