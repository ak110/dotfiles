"""会話・作業ディレクトリ・対象リポジトリは一致の条件にしない（オーケストレーターは交代で会話が変わり、作業ツリーの外で
動くため）。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import io
import json
import os
import pathlib
import secrets
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from agent_toolkit._atk import git_sync_diagnostics as _git_sync_diagnostics
from agent_toolkit._atk import help_text as _atk_help
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._common import config_confirmations, delegated_session, env_values, operation_approvals
from agent_toolkit._common.next_action import ActionableError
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

CHANGE_SUBCOMMANDS = frozenset({"set", "add", "remove", "temporary", "update"})
_CHANGE_FIELDS = ("account", "clear", "config_subcommand", "key", "temporary_action", "until", "value", "wallet_rpc")


@dataclasses.dataclass(frozen=True)
class _Approval:
    path: pathlib.Path
    metadata: dict[str, Any]
    body: str
    request: operation_approvals.OperationRequest
    parts: tuple[str, str, list[str] | None]


def _config_set_key(arguments: Sequence[str]) -> str | None:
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
    try:
        window, _ = claude_quota_guard.observed()
    except OSError, ValueError, sqlite3.Error:
        return None
    reset = window.get("resets_at") if window is not None else None
    return float(reset) if isinstance(reset, int | float) and reset > time.time() else None


def _is_pace_release(values: Mapping[str, Any]) -> bool:
    """保護を越えるかはユーザーがエージェントに任せた利用枠の配分なので、承認の対象から外す。
    pyfltr: allow-comment(判断の理由)
    """
    if values.get("key") != usage_settings.CLAUDE_RESERVE_KEY:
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


def pace_release_guidance(changes: Sequence[Mapping[str, Any]]) -> str:
    if not any(values.get("key") == usage_settings.CLAUDE_RESERVE_KEY for values in changes):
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


def is_protected(values: Mapping[str, Any]) -> bool:
    if values.get("shared_budgets"):
        return True
    subcommand = values.get("config_subcommand")
    if subcommand == "update":
        return _protects_operation(values.get("operation"))
    if subcommand == "temporary":
        return (
            values.get("temporary_action") in ("set", "clear")
            and values.get("key") not in usage_settings.STAGE_MODEL_KEYS
            and not _is_pace_release(values)
        )
    return subcommand in CHANGE_SUBCOMMANDS and values.get("key") in PROTECTED_POLICY_KEYS


def _protects_operation(operation: object) -> bool:
    if not isinstance(operation, dict):
        return True
    action, key = operation.get("action"), operation.get("key")
    if action in ("repo", "array-add", "array-remove"):
        return False
    if action in ("temporary", "temporary-value", "temporary-remove") and key in usage_settings.STAGE_MODEL_KEYS:
        return False
    return action not in ("set", "clear") or not isinstance(key, str) or key in PROTECTED_POLICY_KEYS


@dataclasses.dataclass(frozen=True)
class BudgetApproval:
    budgets: dict[str, str]
    previous_until: str | None

    def check(self, values: Mapping[str, str], others: Sequence[str], until: str | None) -> None:
        for key in others:
            if key in _config_settings.PAYG_BUDGET_KEYS and (
                self.budgets.get(key) != values[key] or until != self.previous_until
            ):
                raise ActionableError(
                    Check.AUTHORITY.explain("週予算の一時指定が変わったため、期限の変更には承認が必要です。"),
                    next_action="`atk config temporary show`で週予算と期限を確認してから再実行する",
                )


def _change_values(namespace: argparse.Namespace, operation: object = None) -> dict[str, Any]:
    found = {name: getattr(namespace, name, None) for name in _CHANGE_FIELDS}
    values = {name: value for name, value in found.items() if value is not None and value is not False}
    if values.get("config_subcommand") == "update":
        values["operation"] = operation
        if not isinstance(operation, dict) or operation.get("action") != "temporary":
            return values
        fields = operation
    elif values.get("temporary_action") == "set":
        fields = values
    else:
        return values
    key, until = fields.get("key"), fields.get("until")
    if key == usage_settings.CLAUDE_RESERVE_KEY or not isinstance(key, str):
        return values
    try:
        state = usage_settings.read_settings()
        current = temporary_settings(state)
        before = state.get("until")
        old_time = usage_settings.deadline(before) if isinstance(before, str) else None
        new_time = usage_settings.deadline(until) if isinstance(until, str) else None
    except OSError, ValueError:
        # SAFETY: 保存時はロック内で実際に期限が変わる予算を照合し、ここで取得できなかった予算の変更を拒む。
        return values
    if old_time != new_time:
        budgets = {name: current[name] for name in sorted(current.keys() & _config_settings.PAYG_BUDGET_KEYS - {key})}
        if budgets:
            values.update(shared_budgets=budgets, previous_until=before)
    return values


def normalize(arguments: Sequence[str], operation: object = None) -> dict[str, Any] | None:
    from agent_toolkit._atk import config as _config

    parser = argparse.ArgumentParser(prog=TOOL_NAME, add_help=False, exit_on_error=False)
    _config.build_parser(parser)
    try:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            namespace = parser.parse_args(list(arguments))
    except SystemExit, argparse.ArgumentError:
        return None
    values = _change_values(namespace, operation)
    if values.get("config_subcommand") == "update" and operation is None:
        return None
    try:
        operation_approvals.fingerprint(values)
    except TypeError, ValueError:
        return None
    return values


def _validate_change(tool_input: dict[str, Any]) -> None:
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
    from agent_toolkit._atk.wi import uwi_thread as _uwi_thread

    tool_input = request["tool_input"]
    limit = operation_approvals.operation_limit(request)
    if tool_input.get("temporary_action") == "set" or tool_input.get("shared_budgets"):
        until = tool_input.get("operation", tool_input).get("until")
        deadline = until if isinstance(until, str) else "明示解除まで"
    elif tool_input.get("config_subcommand") == "temporary":
        deadline = "なし（一時指定を解除する）"
    else:
        deadline = "なし（保存値として残る）"
    changes = _changes(tool_input)
    budgets = tool_input.get("shared_budgets", {})
    for key, amount in budgets.items():
        changes.append((key, amount, amount))
    if budgets:
        changes.append(("共通の期限", tool_input["previous_until"] or "明示解除まで", deadline))
    rows = "\n".join(f"| `{_cell(key)}` | {_cell(before)} | {_cell(after)} |" for key, before, after in changes)
    lead = "実行するコマンド"
    allow = f"エージェントが同じコマンドを{limit}回まで確認なしで実行します。"
    deny = "エージェントは設定を変えずに作業を続けます。"
    if proposal is not None:
        allow = "止まっているprocess-loopが、本文の設定に自分で変え、数分で再開します。"
        deny = "設定を変えず、利用枠の回復を待ちます。"
        lead = "許可した後に、止まっているprocess-loopが自分で行う設定"
    setting = "週予算の期限を含む設定" if budgets else "接続・課金の設定"
    asked = f"このホストの{setting}の変更を許可しますか？"
    if proposal is not None:
        asked = "Claudeの週予算を上げて、process-loopを再開しますか？"
    period = "" if budgets else f"\n\n期限: {deadline}"
    background = f"""{lead}:

```sh
{command}
```

変わる設定:

| キー | 現在の実効値 | 変更後 |
| --- | --- | --- |
{rows}{period}

理由: {reason.strip()}

回答時に、次の記録と実行するコマンドの中身が結び付けられます。

```json
{operation_approvals.request_display(request)}
```"""
    question = _uwi_thread.QuestionInput(
        question=asked,
        choices=(
            _uwi_thread.Choice(ALLOW_CHOICE, allow),
            _uwi_thread.Choice(DENY_CHOICE, deny),
        ),
        body=background,
    )
    metadata = {"permission_request": json.dumps(request, ensure_ascii=False)}
    if proposal is not None:
        metadata["proposal_id"] = proposal
    return _uwi_thread.question_message(question, frontmatter=metadata)


def build_parser(sub: argparse._SubParsersAction) -> None:
    parser = _atk_help.add_command(sub, SUBCOMMAND, **_atk_help.HELP[f"atk config {SUBCOMMAND}"])
    parser.add_argument(
        "--from-wi", action="append", metavar="WI", help="承認を求める元のAWI・UWI名（複数指定可）。元がない時はnone。"
    )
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
        raise ValueError(Check.SECRET.explain("APIキーを承認依頼に書かず、設定画面の「接続・利用枠」で登録してください"))
    tool_input = normalize(arguments, operation)
    if tool_input is None:
        raise ValueError(Check.MISTAKE.explain(f"`atk config`の引数として解析できません: {command_text(arguments)}"))
    if not is_protected(tool_input):
        raise ValueError(
            Check.MISTAKE.explain(f"承認の要らない操作です: {command_text(arguments)}。承認のUWIを出さずに実行してください")
        )
    _validate_change(tool_input)
    request = build_request(tool_input, scope=args.scope)
    command = command_text(arguments, operation)
    message = render_message(request, command=command, reason=args.reason)
    sources = getattr(args, "from_wi", None)
    if not sources and is_agent_environment():
        print("注意: 派生元が未指定。元の依頼があれば--from-wi WI名、なければ--from-wi noneを指定する。", file=sys.stderr)
    if sources and sources != ["none"]:
        from agent_toolkit._atk.wi import frontmatter, origins

        notes = _uwi_scan.private_notes_root()
        if notes is None:
            raise ValueError("元のWIを読むprivate-notesが見つかりません")
        data, body = frontmatter.parse_frontmatter(message) or ({}, message)
        data[origins.KEY] = origins.resolve(notes, sources)
        message = frontmatter.serialize_frontmatter(data, body)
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


def _approvals(root: pathlib.Path, tool_input: dict[str, Any]) -> Iterator[_Approval]:
    from agent_toolkit._atk.wi import entries as _wi_entries
    from agent_toolkit._atk.wi import frontmatter as _frontmatter
    from agent_toolkit._atk.wi import uwi_body as _uwi_body
    from agent_toolkit._atk.wi.constants import WI_ACTIVE_STATES

    for path, _repo, text, _state, _kind in list(
        _wi_entries.iter_entries(root, WI_ACTIVE_STATES, None, "uwi", archive_states=())
    ):
        parsed = _frontmatter.parse_frontmatter(text)
        parts = _uwi_body.approval_parts(parsed[1]) if parsed is not None else None
        if parsed is None or parts is None:
            continue
        metadata, body = parsed
        # process-loopが出した依頼は、止まったホストだけが使う。変更の内容だけで選ぶと、別のホストへの許可を使う。
        # pyfltr: allow-comment(判断の理由)
        if "proposal_id" in metadata:
            continue
        saved = operation_approvals.parse_request(metadata.get("permission_request"))
        if saved is None or saved["tool_name"] != TOOL_NAME:
            continue
        request: operation_approvals.OperationRequest = {**saved, "tool_input": tool_input}
        question, answer, choices = parts
        if operation_approvals.fingerprint(request) == operation_approvals.fingerprint(saved) and operation_approvals.matches(
            metadata, question, answer, request, choices=choices
        ):
            yield _Approval(path, metadata, body, request, parts)


def approved_by(tool_input: dict[str, Any]) -> str | None:
    from agent_toolkit._atk.wi import uwi_scan as _uwi_scan

    try:
        root = _uwi_scan.private_notes_root()
        found = next(_approvals(root, tool_input), None) if root is not None else None
    except OSError, ValueError, RuntimeError:
        return None
    return found.path.name if found is not None else None


def consume(tool_input: dict[str, Any]) -> str | None:
    from agent_toolkit._atk.wi import frontmatter as _frontmatter
    from agent_toolkit._atk.wi import sync as _wi_sync
    from agent_toolkit._atk.wi import uwi_scan as _uwi_scan

    try:
        root = _uwi_scan.private_notes_root()
        found = next(_approvals(root, tool_input), None) if root is not None else None
        if root is None or found is None:
            return None
        question, answer, choices = found.parts
        with _wi_sync.DEFAULT_STORAGE.mutation(root) as mutation:
            latest = _frontmatter.parse_frontmatter(found.path.read_text(encoding="utf-8"))
            if (
                latest is None
                or latest[1] != found.body
                or latest[0].get("permission_request") != found.metadata.get("permission_request")
            ):
                return None
            metadata = latest[0]
            if not operation_approvals.consume(metadata, question, answer, found.request, choices=choices):
                return None
            _frontmatter.write_entry_text(found.path, _frontmatter.serialize_frontmatter(metadata, found.body))
            mutation.commit("chore: 設定の変更の承認を消費する", [str(found.path.relative_to(root))])
    except OSError, ValueError, RuntimeError:
        return None
    return found.path.name


def authorize(args: argparse.Namespace, operation: object = None) -> BudgetApproval | None:
    """保存の直前で、解析済みの引数から判定する。フックは実行前の文字列しか読めず、書き方によって見逃す。
    pyfltr: allow-comment(判断の理由)
    """
    session_id = delegated_session.current_conversation_session_id(os.environ) or ""
    if not (is_agent_environment() or session_id or delegated_session.is_delegated(os.environ)):
        return None
    tool_input = _change_values(args, operation)
    approval = BudgetApproval(tool_input.get("shared_budgets", {}), tool_input.get("previous_until"))
    if not is_protected(tool_input):
        return approval
    _validate_change(tool_input)
    if session_id and config_confirmations.consume(session_id, operation_approvals.fingerprint(tool_input)):
        return approval
    if name := consume(tool_input):
        print(f"UWI {name}でユーザーが承認した変更として実行する。", file=sys.stderr)
        return approval
    interactive = delegated_session.is_claude_shell(os.environ) and not delegated_session.is_delegated(os.environ)
    raise ActionableError(
        Check.AUTHORITY.explain(
            "接続・課金の設定または一時指定の変更には、ユーザーの承認が要ります。何も保存していません。"
            + pace_release_guidance([tool_input])
        ),
        next_action=(
            "変数・関数・`xargs`などを使わず、キーと値を直接書いた`atk config`のコマンドで実行すると、ユーザーへ確認が出る。"
            f"確認に答える人がいない実行では、{NEXT_ACTION}"
            if interactive
            else NEXT_ACTION
        ),
    )
