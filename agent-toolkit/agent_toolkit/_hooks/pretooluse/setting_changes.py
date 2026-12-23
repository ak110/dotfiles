"""接続・課金の設定か一時指定を変えるコマンドの検出。確認を求めるhookと確認に答えるhookで使う。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses

lazy from agent_toolkit._atk import config_approvals
lazy from agent_toolkit._common.bash_invocations import extract_bash_invocations, heredoc_substitution_commands
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import is_atk_command, strip_redirections


@dataclasses.dataclass(frozen=True)
class SettingChanges:
    writes: list[tuple[str, ...]]
    substituted: bool

    def __bool__(self) -> bool:
        return bool(self.writes) or self.substituted


def protected_changes(command: str) -> SettingChanges:
    if "config" not in command:
        return SettingChanges([], False)
    return SettingChanges(
        _setting_writes(command),
        any(_setting_writes(source, bash=True) for source in heredoc_substitution_commands(command)),
    )


def _setting_writes(command: str, *, bash: bool = False) -> list[tuple[str, ...]]:
    segments = (
        [invocation.segment for invocation in extract_bash_invocations(command)]
        if bash
        else extract_execution_segments(command)
    )
    writes: list[tuple[str, ...]] = []
    for segment in segments:
        tokens = segment.tokens
        if not segment.resolved or not tokens or not is_atk_command(tokens) or tokens[1:2] != ("config",):
            continue
        arguments = strip_redirections(tokens[2:])
        if arguments[:1] == ("update",) and "--help" not in arguments and "-h" not in arguments:
            operation = config_approvals.update_operation(command) if len(segments) == 1 else None
            if operation is None or config_approvals.protects_update(operation):
                writes.append(arguments)
        elif config_approvals.protects_arguments(arguments):
            writes.append(arguments)
    return writes
