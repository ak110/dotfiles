"""接続・課金の設定の変更をユーザーが承認するUWIの生成と、実行するコマンドとの照合・消費を持つ。  pyfltr: allow-comment

承認の要求は操作承認（`operation_approvals`）と同じ形で、`tool_input`に変更の中身を正規化した値を入れる。
会話・作業ディレクトリ・対象リポジトリは一致の条件にしない（オーケストレーターは交代で会話が変わり、作業ツリーの外で動くため）。
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import io
import json
import re
import secrets
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from typing import Any

from agent_toolkit._atk import git_sync_diagnostics as _git_sync_diagnostics
from agent_toolkit._atk import help_text as _atk_help
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common import env_values, operation_approvals
from agent_toolkit._common.bash_invocations import STATIC_UNKNOWN
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_settings as _config_settings
lazy from agent_toolkit._atk import config_usage_view
lazy from agent_toolkit._atk.config_resolution import resolve_mutable_setting
lazy from agent_toolkit._common import claude_quota_guard, usage_forecast, usage_settings
lazy from agent_toolkit._common.usage_settings import temporary_settings

TOOL_NAME = "atk config"
ALLOW_CHOICE = "許可する"
DENY_CHOICE = "許可しない"
SUBCOMMAND = "approval-request"

PROTECTED_POLICY_KEYS = frozenset(
    {
        "claude_payg_weekly_budget_usd",
        "codex_payg_weekly_budget_usd",
        "claude_payg_account",
        "codex_payg_account",
        "claude_code_mode",
        "account_settings",
        "gemini_payg_weekly_budget_usd",
        "gemini_payg_account",
    }
)

NEXT_ACTION = (
    f"`atk config {SUBCOMMAND} --reason '<理由>' -- <atk configに続く引数>`で変更内容を書いた承認のUWIを出し、"
    "ユーザーが「許可する」と回答した後に同じコマンドを実行してください。"
)

_EXCLUDED_FIELDS = frozenset({"json"})


def _config_set_key(arguments: Sequence[str]) -> str | None:
    """先頭の操作名（`set`・`clear`）の後から、オプションの位置によらずキー（最初の位置引数）を返す。  pyfltr: allow-comment"""
    skip_next = False
    for argument in arguments[1:]:
        if skip_next:
            skip_next = False
        elif argument in ("--account", "--until"):
            skip_next = True
        elif not argument.startswith("-"):
            return argument
    return None


def _next_claude_reset() -> float | None:
    """Claudeの全体週次枠の次回リセット。観測がないか、観測したリセットを過ぎていれば`None`を返す。  pyfltr: allow-comment"""
    try:
        window, _ = claude_quota_guard.observed()
    except OSError, ValueError, sqlite3.Error:
        return None
    reset = window.get("resets_at") if window is not None else None
    return float(reset) if isinstance(reset, int | float) and reset > time.time() else None


def _is_pace_release(arguments: Sequence[str]) -> bool:
    """Claude週次枠のペース保護だけを、次回リセットまで外す一時指定か、その戻しかを返す。  pyfltr: allow-comment

    保護を越えるかはユーザーがエージェントに任せた利用枠の配分なので、承認の対象から外す。
    外してよい場面かは、hookでは判定できないため、auto modeの許可ルール`Delegated Quota Allocation`とdelegateスキルが定める。
    """
    if usage_settings.CLAUDE_RESERVE_KEY not in arguments:
        return False
    values = normalize(arguments)
    if values is None or values.get("key") != usage_settings.CLAUDE_RESERVE_KEY:
        return False
    if values.get("temporary_action") == "clear":
        return True
    until = values.get("until")
    if values.get("value") != "off" or not isinstance(until, str):
        return False
    try:
        limit = usage_settings.deadline(until)
    except ValueError:
        return False
    reset = _next_claude_reset()
    return reset is not None and (limit <= reset or usage_forecast.same_window(limit, reset))


def pace_release_guidance(writes: Sequence[Sequence[str]]) -> str:
    """承認の対象になったペース保護の解除を、承認の要らない形へ直す方法を返す。対象がなければ空。  pyfltr: allow-comment"""
    if not any(usage_settings.CLAUDE_RESERVE_KEY in arguments for arguments in writes):
        return ""
    reset = _next_claude_reset()
    if reset is None:
        return (
            f"{usage_settings.CLAUDE_RESERVE_KEY}の解除は次回リセットまでなら承認が要りません。"
            "今は次回リセットを確認できないため、`atk config usage --refresh`で観測してから再実行してください。"
        )
    until = datetime.datetime.fromtimestamp(reset).astimezone().isoformat(timespec="seconds")
    return (
        f"{usage_settings.CLAUDE_RESERVE_KEY}の解除は、次回リセットまでなら承認が要りません。"
        f"`atk config temporary set {usage_settings.CLAUDE_RESERVE_KEY} off --until {until}`で実行してください。"
    )


def unread_key_guidance(writes: Sequence[Sequence[str]]) -> str:
    """キーを読めないために承認の対象とした変更を、読める形へ直す方法を返す。なければ空。  pyfltr: allow-comment"""
    keys = (_config_set_key(arguments[1:] if arguments[0] == "temporary" else arguments) for arguments in writes)
    if not any(key is not None and STATIC_UNKNOWN in key for key in keys):
        return ""
    return (
        "キーを変数などから読めないため、接続・課金の設定とみなしています。ほかの設定なら、キーを直接書いて実行してください。"
    )


def protects_arguments(arguments: Sequence[str]) -> bool:
    """`atk config`に続く引数（`update`を除く）が接続・課金の設定か、その一時指定を書き換えるかを返す。  pyfltr: allow-comment

    工程別モデルは利用枠の配分としてエージェントが決めるため、保存値も一時指定も対象から外す。
    キーを省いた`temporary clear`は従量課金の一時指定も消すため、対象に残す。
    """
    arguments = tuple(arguments)
    if "--help" in arguments or "-h" in arguments:
        return False
    if arguments[:2] in {("temporary", "set"), ("temporary", "clear")}:
        return _config_set_key(arguments[1:]) not in usage_settings.STAGE_MODEL_KEYS and not _is_pace_release(arguments)
    if arguments[:1] != ("set",) or (key := _config_set_key(arguments)) is None:
        return False
    # 変数などで読めないキーは、保護の対象を指しうるため承認を求める。  # pyfltr: allow-comment
    return key in PROTECTED_POLICY_KEYS or STATIC_UNKNOWN in key


def protects_update(operation: object) -> bool:
    """`atk config update`へ渡す操作が保護の対象かを返す。読めない操作は保護する。  pyfltr: allow-comment"""
    if not isinstance(operation, dict):
        return True
    action = operation.get("action")
    if action in ("repo", "array-add", "array-remove"):
        return False
    key = operation.get("key")
    if action in ("clear", "temporary", "temporary-value", "temporary-remove") and key in usage_settings.STAGE_MODEL_KEYS:
        return False
    return action != "set" or not isinstance(key, str) or key in PROTECTED_POLICY_KEYS


def update_operation(command: str) -> object | None:
    """`atk config update <<'EOF'`の形の1コマンドから操作のJSONを返す。この形でなければ`None`を返す。  pyfltr: allow-comment"""
    from agent_toolkit._common.heredocs import heredoc_bodies

    bodies = heredoc_bodies(command)
    if len(bodies) != 1 or bodies[0].expands:
        return None
    body = bodies[0]
    # 別のリダイレクトが入力を置き換える形式は、heredocの本文から判定しない。  # pyfltr: allow-comment
    if not re.fullmatch(r"""\s*atk\s+config\s+update\s+<<\s*(['"])[A-Za-z0-9_]+\1\s*""", command[: body.start]):
        return None
    if body.end == len(command):
        return None
    try:
        return json.loads(command[body.start : body.end])
    except ValueError:
        return None


def normalize(arguments: Sequence[str], operation: object = None) -> dict[str, Any] | None:
    """`atk config`に続く引数を、オプションの書き順と出力の形（`--json`）によらない変更の中身へ直す。  pyfltr: allow-comment

    解析できない引数は`None`を返す。`update`は標準入力に渡す操作（`operation`）を中身に含める。
    """
    from agent_toolkit._atk import config as _config

    parser = argparse.ArgumentParser(prog=TOOL_NAME, add_help=False, exit_on_error=False)
    _config.build_parser(parser)
    try:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            namespace = parser.parse_args(list(arguments))
    except SystemExit, argparse.ArgumentError:
        return None
    values: dict[str, Any] = {}
    for name, value in sorted(vars(namespace).items()):
        if name in _EXCLUDED_FIELDS or value is None or value is False:
            continue
        if not isinstance(value, str | bool | int | list):
            return None
        values[name] = value
    if values.get("config_subcommand") == "update":
        if operation is None:
            return None
        values["operation"] = operation
    try:
        operation_approvals.fingerprint(values)
    except TypeError, ValueError:
        return None
    return values


def _validate_change(tool_input: dict[str, Any]) -> None:
    """実行時に断られる変更について、ユーザーへ承認を求めない。  pyfltr: allow-comment"""
    from agent_toolkit._atk import config as _config
    from agent_toolkit._atk import config_screen

    key, value, until = (tool_input.get(name) for name in ("key", "value", "until"))
    if tool_input["config_subcommand"] == "update":
        config_screen.validate_update(config_screen.settings_operation(tool_input["operation"]))
    elif tool_input["config_subcommand"] == "temporary":
        config_usage_view.validate_temporary(key, value, until)
    else:
        _config.validate_set(str(key), value, account=tool_input.get("account"), clear=bool(tool_input.get("clear")))


def build_request(tool_input: dict[str, Any], *, scope: str = "once") -> operation_approvals.OperationRequest:
    return {
        "request_id": secrets.token_hex(8),
        "tool_name": TOOL_NAME,
        "tool_input": tool_input,
        "cwd": "*",
        "target_repo": "*",
        "scope": scope,
        "allow_choice": ALLOW_CHOICE,
    }


def _current(key: str, *, account: str | None = None) -> str:
    try:
        return resolve_mutable_setting(key, account=account)
    except ValueError as error:
        return f"（読めない: {error}）"


def _changes(tool_input: dict[str, Any]) -> list[tuple[str, str, str]]:
    """変わるキーと、現在の実効値、変更後の値の行を返す。  pyfltr: allow-comment"""
    subcommand = tool_input.get("config_subcommand")
    key = tool_input.get("key")
    account = tool_input.get("account")
    if subcommand == "set" and isinstance(key, str):
        after = (
            f"既定値（{_config_settings.MUTABLE_KEY_DEFAULTS.get(key, '')}）"
            if tool_input.get("clear")
            else str(tool_input.get("value"))
        )
        return [(key, _current(key, account=account), after)]
    if subcommand == "temporary" and tool_input.get("temporary_action") == "set" and isinstance(key, str):
        if key == usage_settings.CLAUDE_RESERVE_KEY:
            return [(key, temporary_settings().get(key, "期間配分の方針"), str(tool_input.get("value")))]
        return [(key, _current(key), str(tool_input.get("value")))]
    if subcommand == "temporary":
        try:
            current = temporary_settings()
        except ValueError as error:
            return [("一時指定", f"（読めない: {error}）", "一時指定を解除し、通常設定に戻す")]
        keys = [key] if isinstance(key, str) else sorted(current)
        return [(name, current.get(name, "（一時指定なし）"), "一時指定を解除し、通常設定に戻す") for name in keys]
    operation = tool_input.get("operation")
    if isinstance(operation, dict) and operation.get("action") == "set" and isinstance(item := operation.get("key"), str):
        return [(item, _current(item), str(operation.get("value")))]
    return [("（操作）", "", json.dumps(operation, ensure_ascii=False))]


def command_text(arguments: Sequence[str], operation: object = None) -> str:
    command = shlex.join(["atk", "config", *arguments])
    if operation is None:
        return command
    return f"{command} <<'EOF'\n{json.dumps(operation, ensure_ascii=False)}\nEOF"


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ") or "-"


def render_message(
    request: operation_approvals.OperationRequest, *, command: str, reason: str, proposal: str | None = None
) -> str:
    """承認のUWIの原稿を固定の雛形から組み立てる。エージェントが渡すのはコマンドと理由だけにする。  pyfltr: allow-comment"""
    from agent_toolkit._atk.wi import uwi_thread as _uwi_thread

    tool_input = request["tool_input"]
    limit = operation_approvals.operation_limit(request)
    if tool_input.get("temporary_action") == "set":
        until = tool_input.get("until")
        deadline = until if isinstance(until, str) else "明示解除まで"
    elif tool_input.get("config_subcommand") == "temporary":
        deadline = "なし（一時指定を解除する）"
    else:
        deadline = "なし（保存値として残る）"
    rows = "\n".join(f"| `{_cell(key)}` | {_cell(before)} | {_cell(after)} |" for key, before, after in _changes(tool_input))
    allow = f"エージェントが同じコマンドを{limit}回まで確認なしで実行します。"
    deny = "エージェントは設定を変えずに作業を続けます。"
    if proposal is not None:
        allow = f"エージェントに同じコマンドの実行を{limit}回まで許可します。回答だけでは設定は変わりません。"
        deny = "設定を変えず、利用枠の回復を待ちます。"
    background = f"""このホストの`atk`の設定について、エージェントが次のコマンドを実行してよいかを尋ねます。
「許可する」と答えると、{allow}
値・並び・期限・キーのどれかが違うコマンドは通らず、エージェントは承認のUWIを出し直します。

実行するコマンド:

```sh
{command}
```

変わる設定:

| キー | 現在の実効値 | 変更後 |
| --- | --- | --- |
{rows}

期限: {deadline}

理由: {reason.strip()}

回答時に、次の記録と実行するコマンドの中身が結び付けられます。

```json
{operation_approvals.request_display(request)}
```"""
    question = _uwi_thread.QuestionInput(
        question=f"接続・課金の設定の変更 `{_cell(command.splitlines()[0])}` を許可しますか？",
        choices=(
            _uwi_thread.Choice(ALLOW_CHOICE, allow),
            _uwi_thread.Choice(DENY_CHOICE, deny),
        ),
        reason="[出所: なし] 変更を実行するエージェントは、自分の変更を承認できません。",
        verification="不要（変更の可否を決める判断で、環境の状態を確かめずに答えられる）",
        body=background,
    )
    metadata = {"permission_request": json.dumps(request, ensure_ascii=False)}
    if proposal is not None:
        metadata["proposal_id"] = proposal
    return _uwi_thread.question_message(question, frontmatter=metadata)


def build_parser(sub: argparse._SubParsersAction) -> None:
    parser = _atk_help.add_command(sub, SUBCOMMAND, **_atk_help.HELP[f"atk config {SUBCOMMAND}"])
    parser.add_argument("--reason", required=True, metavar="TEXT", help="変更する理由。UWIの「理由」の欄にそのまま載る。")
    parser.add_argument("--scope", default="once", metavar="SCOPE", help="承認で実行できる回数。`once`（既定）か`count:N`。")
    parser.add_argument(
        "--target-repo",
        metavar="REPO",
        help="UWIを置く対象リポジトリ（`atk wi add --target-repo`と同じ指定）。省略時は作業ディレクトリのリポジトリ。",
    )
    parser.add_argument("--dry-run", action="store_true", help="保存せずにUWIの原稿を標準出力へ書く。")
    parser.add_argument(
        "config_arguments",
        nargs=argparse.REMAINDER,
        metavar="-- ARGS",
        help="実行したい`atk config`に続く引数。`update`は操作のJSONを標準入力へ渡す。",
    )


def cmd_approval_request(args: argparse.Namespace) -> int:
    from agent_toolkit._atk.wi import add as _wi_add
    from agent_toolkit._atk.wi import repo as _wi_repo
    from agent_toolkit._atk.wi import sync as _wi_sync
    from agent_toolkit._atk.wi import uwi_scan as _uwi_scan

    arguments = list(args.config_arguments)
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    if arguments[:2] == ["atk", "config"]:
        arguments = arguments[2:]
    if not args.reason.strip():
        raise ValueError(Check.MISTAKE.explain("--reasonに変更する理由を書いてください"))
    if operation_approvals.operation_limit({"scope": args.scope}) is None:
        raise ValueError(Check.MISTAKE.explain(f"--scopeは`once`か`count:N`で指定してください: {args.scope}"))
    operation = json.load(sys.stdin) if arguments == ["update"] else None
    target = operation.get("key") if isinstance(operation, dict) else _config_set_key(arguments)
    if target in (*env_values.GEMINI_KEYS, "gemini_api_key"):
        raise ValueError(Check.SECRET.explain("APIキーを承認依頼に書かず、設定画面の「接続・資格情報」で登録してください"))
    if not (protects_update(operation) if arguments == ["update"] else protects_arguments(arguments)):
        raise ValueError(
            Check.MISTAKE.explain(f"承認の要らない操作です: {command_text(arguments)}。承認のUWIを出さずに実行してください")
        )
    tool_input = normalize(arguments, operation)
    if tool_input is None:
        raise ValueError(Check.MISTAKE.explain(f"`atk config`の引数として解析できません: {command_text(arguments)}"))
    _validate_change(tool_input)
    request = build_request(tool_input, scope=args.scope)
    command = command_text(arguments, operation)
    message = render_message(request, command=command, reason=args.reason)
    if args.dry_run:
        print(message)
        return 0
    root = _uwi_scan.private_notes_root()
    if root is None:
        raise ValueError("private-notesが見つからないため承認のUWIを保存できません")
    target_repo, _worktree = _wi_repo.resolve_add_target(args.target_repo)
    try:
        filename = _wi_add.add_entries(
            root,
            messages=[message],
            target_repo=target_repo,
            source="agent",
            now=datetime.datetime.now(datetime.UTC),
            entry_type="uwi",
            question_type="choice",
            storage=_wi_sync.DEFAULT_STORAGE,
            submitter_session=_wi_add.resolve_submitter_session(),
            diagnose_commit_identity=True,
        )[0]
    except _wi_add.AddCommitError as error:
        _outcome.report_failure(error.reason, next_action=error.next_action)
        return 1
    except subprocess.CalledProcessError as error:
        if not _git_sync_diagnostics.is_reported(error):
            raise
        _outcome.report_info("再実行の前に承認のUWIが既に保存されていないか確認する。保存済みなら承認依頼を出し直さない")
        return 1
    _outcome.report_success(f"承認のUWIを保存した: {filename}")
    print(f"「{ALLOW_CHOICE}」の回答の後に、次のコマンドをそのまま実行する（値を変える時はUWIを出し直す）:")
    print(command)
    return 0


def consume(tool_input: dict[str, Any], *, session_id: str, tool_use_id: str) -> str | None:
    """回答済みの承認のうち中身が一致するものを1回分消費し、消費したUWIの名前を返す。  pyfltr: allow-comment

    読み取りから消費までの間に他のプロセスが同じUWIを書き換えたら消費せず、通常の確認か拒否へ戻す。
    """
    from agent_toolkit._atk.wi import entries as _wi_entries
    from agent_toolkit._atk.wi import frontmatter as _frontmatter
    from agent_toolkit._atk.wi import sync as _wi_sync
    from agent_toolkit._atk.wi import uwi_body as _uwi_body
    from agent_toolkit._atk.wi import uwi_scan as _uwi_scan
    from agent_toolkit._atk.wi.constants import WI_ACTIVE_STATES

    root = _uwi_scan.private_notes_root()
    if root is None:
        return None
    try:
        for path, _repo, text, _state, _kind in list(_wi_entries.iter_entries(root, WI_ACTIVE_STATES, None, "uwi")):
            parsed = _frontmatter.parse_frontmatter(text)
            parts = _uwi_body.approval_parts(parsed[1]) if parsed is not None else None
            if parsed is None or parts is None:
                continue
            metadata, body = parsed
            saved = operation_approvals.parse_request(metadata.get("permission_request"))
            if saved is None or saved["tool_name"] != TOOL_NAME:
                continue
            request = {**saved, "tool_input": tool_input}
            question, answer, choices = parts
            if operation_approvals.fingerprint(request) != operation_approvals.fingerprint(
                saved
            ) or not operation_approvals.matches(metadata, question, answer, request, choices=choices):
                continue
            with _wi_sync.DEFAULT_STORAGE.mutation(root) as mutation:
                latest = _frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
                if (
                    latest is None
                    or latest[1] != body
                    or latest[0].get("permission_request") != metadata.get("permission_request")
                ):
                    return None
                metadata = latest[0]
                if not operation_approvals.consume(metadata, question, answer, request, choices=choices):
                    return None
                metadata["operation_approval_last_use"] = {
                    "at": datetime.datetime.now().astimezone().isoformat(),
                    "session_id": session_id,
                    "tool_use_id": tool_use_id,
                }
                _frontmatter.write_entry_text(path, _frontmatter.serialize_frontmatter(metadata, body))
                mutation.commit("chore: 設定の変更の承認を消費する", [str(path.relative_to(root))])
            return path.name
    except OSError, ValueError, RuntimeError:
        return None
    return None


def consume_for_command(arguments: Sequence[str], command: str, *, session_id: str, tool_use_id: str) -> str | None:
    """承認はコマンド全体に効くため、承認した1つの`atk config`だけから成るコマンドに限って照合する。  pyfltr: allow-comment

    連結・パイプ・環境変数の前置・リダイレクト・置換を含むコマンドは照合せず、通常の確認か拒否へ戻す。
    """
    from agent_toolkit._common.shell_segments import extract_execution_segments

    if len(extract_execution_segments(command)) != 1:
        return None
    operation = None
    if tuple(arguments[:1]) == ("update",):
        # pyfltr: allow-comment 字句の`<<EOF`は引数ではないため、厳密な形を確かめた`update_operation`の結果だけを使う。
        operation = update_operation(command)
        arguments = ("update",)
    else:
        try:
            words = shlex.split(command)
        except ValueError:
            return None
        if words[1:] != ["config", *arguments] or "$" in command or "`" in command:
            return None
    tool_input = normalize(arguments, operation)
    if tool_input is None:
        return None
    return consume(tool_input, session_id=session_id, tool_use_id=tool_use_id)
