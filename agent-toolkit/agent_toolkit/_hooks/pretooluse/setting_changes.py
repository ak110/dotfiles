from __future__ import annotations

import json
from typing import Any

lazy from agent_toolkit._atk import config_approvals
lazy from agent_toolkit._common import config_confirmations
lazy from agent_toolkit._common.bash_invocations import extract_bash_effects
lazy from agent_toolkit._common.bash_tokens import STATIC_UNKNOWN
lazy from agent_toolkit._common.powershell_commands import powershell_commands
lazy from agent_toolkit._common.shell_tokens import is_atk_command


def unapproved(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [change for change in changes if config_approvals.approved_by(change) is None]


def confirmation_prefix(*, powershell: bool) -> str:
    prefix = "$env:" if powershell else "export "
    return f"{prefix}{config_confirmations.CONFIRMATION_ENV}="


def protected_changes(command: str, *, powershell: bool = False) -> list[dict[str, Any]]:
    """確認を先に出すために、普通の書き方の変更だけを読む。読めない変更は、実行した`atk config`が断る。
    pyfltr: allow-comment(判断の理由)
    """
    if "config" not in command:
        return []
    if powershell:
        found = [_change(tokens, None) for tokens in powershell_commands(command)[0]]
    else:
        found = [
            _change(item.variable_tokens, None if item.stdin_expands else item.stdin_text)
            for item in extract_bash_effects(command)
        ]
    return [change for change in found if change is not None]


def is_plain(command: str) -> bool:
    invocations = extract_bash_effects(command)
    return len(invocations) == 1 and not (
        invocations[0].output_redirected or invocations[0].environment_assignments or invocations[0].background
    )


def _change(tokens: tuple[str, ...], stdin: str | None) -> dict[str, Any] | None:
    arguments = tokens[2:]
    if (
        not is_atk_command(tokens)
        or tokens[1:2] != ("config",)
        or not config_approvals.CHANGE_SUBCOMMANDS.intersection(arguments[:1])
        or any(STATIC_UNKNOWN in argument for argument in arguments)
    ):
        return None
    try:
        operation = json.loads(stdin) if stdin is not None else None
    except ValueError:
        return None
    change = config_approvals.normalize(arguments, operation)
    return change if change is not None and config_approvals.is_protected(change) else None
