"""接続・課金の設定か一時指定を変えるコマンドの検出。確認を求めるhookと確認に答えるhookで使う。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator

lazy from agent_toolkit._atk import config_approvals
lazy from agent_toolkit._common.bash_invocations import extract_bash_effects, heredoc_substitution_commands
lazy from agent_toolkit._common.shell_segments import extract_execution_segments, shell_execution_target
lazy from agent_toolkit._common.shell_tokens import is_atk_command, strip_redirections


@dataclasses.dataclass(frozen=True)
class SettingChanges:
    writes: list[tuple[str, ...]]
    substituted: bool

    def __bool__(self) -> bool:
        return bool(self.writes) or self.substituted


def protected_changes(command: str, *, powershell: bool = False) -> SettingChanges:
    if "config" not in command:
        return SettingChanges([], False)
    return SettingChanges(
        list(_segment_writes(command) if powershell else _bash_writes(command)),
        any(True for source in heredoc_substitution_commands(command) for _ in _bash_writes(source)),
    )


def _bash_writes(command: str) -> Iterator[tuple[str, ...]]:
    """`if`・`for`・括弧・コマンド置換の中と、同じコマンドで代入した変数まで読む。  pyfltr: allow-comment"""
    invocations = extract_bash_effects(command)
    if not invocations:
        # 解析できない構文では、区切りごとの判定へ戻し、読める範囲の変更を通さない。  # pyfltr: allow-comment
        yield from _segment_writes(command)
        return
    for invocation in invocations:
        tokens = invocation.variable_tokens
        yield from _writes(tokens, command, single=len(invocations) == 1)
        if invocation.stdin_text is not None and _reads_script_from_stdin(tokens):
            yield from _bash_writes(invocation.stdin_text)


def _reads_script_from_stdin(tokens: tuple[str, ...]) -> bool:
    return shell_execution_target((*tokens[:1], "script")) is not None and shell_execution_target(tokens) is None


def _segment_writes(command: str) -> Iterator[tuple[str, ...]]:
    segments = extract_execution_segments(command)
    for segment in segments:
        if segment.resolved:
            yield from _writes(segment.tokens, command, single=len(segments) == 1)


def _writes(tokens: tuple[str, ...], command: str, *, single: bool) -> Iterator[tuple[str, ...]]:
    if not is_atk_command(tokens) or tokens[1:2] != ("config",):
        return
    arguments = strip_redirections(tokens[2:])
    if arguments[:1] == ("update",) and "--help" not in arguments and "-h" not in arguments:
        operation = config_approvals.update_operation(command) if single else None
        if operation is None or config_approvals.protects_update(operation):
            yield arguments
    elif config_approvals.protects_arguments(arguments):
        yield arguments
