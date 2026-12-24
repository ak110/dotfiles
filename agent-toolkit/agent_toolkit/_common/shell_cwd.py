from __future__ import annotations

import dataclasses
import os
import re
from collections.abc import Iterator

from agent_toolkit._common.bash_invocations import (
    BashInvocation,
    extract_bash_effects,
    extract_bash_invocations,
)
from agent_toolkit._common.shell_segments import skip_env_assignments

_PUSHD_STACK_ROTATION_PATTERN = re.compile(r"^[+-]\d+$")


@dataclasses.dataclass(frozen=True)
class CwdResolution:
    path: str
    resolved: bool
    unresolved_expression: str | None = None


def bash_invocation_cwds(
    command: str, cwd: str = "", *, effects: bool = False, script_bodies: bool = False, unknown_moves: bool = True
) -> Iterator[tuple[BashInvocation, CwdResolution]]:
    initial = CwdResolution(cwd, bool(cwd))
    positions: dict[tuple[object, ...], CwdResolution] = {(): initial}
    for invocation in (
        extract_bash_effects(command, script_bodies=script_bodies) if effects else extract_bash_invocations(command)
    ):
        scope = invocation.cwd_scope
        for length in range(1, len(scope) + 1):
            positions.setdefault(scope[:length], positions[scope[: length - 1]])
        current = positions[scope]
        yield invocation, current
        if not invocation.execution_known:
            if invocation.segment.tokens and unknown_moves:
                positions[scope] = CwdResolution("", False, invocation.segment.tokens[0])
            continue
        change = resolve_cwd_change(list(invocation.segment.tokens), current)
        if change is not None:
            positions[scope] = change


def resolve_cwd_change(tokens: list[str], current_cwd: CwdResolution) -> CwdResolution | None:
    start = skip_env_assignments(tokens, 0)
    if start >= len(tokens):
        return None
    if tokens[start] in ("cd", "pushd"):
        changed = _apply_cd(tokens, start, current_cwd)
        return (
            dataclasses.replace(changed, unresolved_expression=changed.unresolved_expression or tokens[start])
            if not changed.resolved
            else changed
        )
    if tokens[start] == "popd":
        return CwdResolution("", False, "popd")
    return None


def _apply_cd(tokens: list[str], start: int, current_cwd: CwdResolution) -> CwdResolution:
    if start + 1 >= len(tokens):
        return CwdResolution("", False)
    arguments = tokens[start + 1 :]
    terminators = [index for index, argument in enumerate(arguments) if argument == "--"]
    first_terminator = terminators[0] if terminators else len(arguments)
    option_arguments = arguments[:first_terminator]
    if tokens[start] == "pushd":
        if "-n" in option_arguments:
            return current_cwd
        if option_arguments and _PUSHD_STACK_ROTATION_PATTERN.fullmatch(option_arguments[0]):
            return CwdResolution("", False)
    if len(terminators) > 1:
        return CwdResolution("", False)
    if terminators:
        target_index = terminators[0] + 1
        if target_index >= len(arguments):
            return CwdResolution("", False)
        target = arguments[target_index]
    else:
        target = arguments[0]
    if not target or target.startswith("-"):
        return CwdResolution("", False)
    return _normalize_relative(target, current_cwd)


def _contains_shell_expansion(value: str) -> bool:
    return any(marker in value for marker in ("\x00", "$", "`", "~", "*", "?", "[", "{"))


def _normalize_relative(target: str, current_cwd: CwdResolution) -> CwdResolution:
    if _contains_shell_expansion(target):
        return CwdResolution("", False, target)
    if os.path.isabs(target):
        return CwdResolution(os.path.normpath(target), True)
    if not current_cwd.resolved:
        return CwdResolution("", False, current_cwd.unresolved_expression)
    return CwdResolution(os.path.normpath(os.path.join(current_cwd.path, target)), True)
