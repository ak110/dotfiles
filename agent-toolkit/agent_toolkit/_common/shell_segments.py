from __future__ import annotations

import dataclasses
import re
from collections.abc import Sequence

from agent_toolkit._common.uv_arguments import (
    is_agent_toolkit_script_invocation,
    is_python_token,
    resolve_runtime_invocation,
    resolve_uv_execution_index,
)

ENV_ASSIGN_PATTERN = re.compile(r"^[A-Za-z_]\w*=")


@dataclasses.dataclass(frozen=True)
class _PrefixOptions:
    short_flags: str
    short_valued: str
    long_flags: frozenset[str]
    long_valued: frozenset[str]


_ENV_OPTIONS = _PrefixOptions(
    "i0v",
    "u",
    frozenset(
        {
            "--ignore-environment",
            "--null",
            "--debug",
            "--list-signal-handling",
            "--block-signal",
            "--default-signal",
            "--ignore-signal",
        }
    ),
    frozenset({"--unset"}),
)
"""`-S`・`--split-string`は値が実行するコマンドそのものであり、走査から除くと実行されるコマンドが実行位置から外
れるため含めない。
`-C`・`--chdir`は実行するコマンドの作業ディレクトリを変え、作業ディレクトリで判定する検査が元の作業ディレクトリを前提
に判定してしまうため含めない。 pyfltr: allow-comment(判断の理由)
"""

_SUDO_OPTIONS = _PrefixOptions(
    "ABbEHkNnPS",
    "CghprTtUu",
    frozenset(
        {
            "--askpass",
            "--background",
            "--bell",
            "--no-update",
            "--non-interactive",
            "--preserve-env",
            "--preserve-groups",
            "--reset-timestamp",
            "--set-home",
            "--stdin",
        }
    ),
    frozenset(
        {
            "--close-from",
            "--command-timeout",
            "--group",
            "--host",
            "--other-user",
            "--prompt",
            "--role",
            "--type",
            "--user",
        }
    ),
)
"""作業ディレクトリやルートを変える`-D`・`-R`と、シェルを通して実行する`-i`・`-s`は、実行位置を確定できないため含めない。
pyfltr: allow-comment(判断の理由)
"""
_TIMEOUT_OPTIONS = _PrefixOptions(
    "fpv", "ks", frozenset({"--foreground", "--preserve-status", "--verbose"}), frozenset({"--kill-after", "--signal"})
)

_EXEC_PREFIX_WITHOUT_OPTIONS: frozenset[str] = frozenset({"command", "nohup", "uvx", "xargs"})
"""`-`始まりトークンが続く場合は、引数を取るか否かがコマンドの実装やバージョンにより異なり値の境界を確定できないため、
その区間を実行位置未確定として扱う。 pyfltr: allow-comment(判断の理由)
"""

_TIMEOUT_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")

_SHELL_TOKENS: frozenset[str] = frozenset({"sh", "bash", "dash", "zsh"})


PIPE_SEPARATORS: frozenset[str] = frozenset({"|", "|&"})
"""`;`・`&&`・`||`・`&`は前段の標準出力を後段へ渡さないため、別のパイプラインの開始として扱う。
pyfltr: allow-comment(判断の理由)
"""


@dataclasses.dataclass(frozen=True)
class ExecutionSegment:
    tokens: tuple[str, ...]
    resolved: bool
    is_agent_toolkit_script: bool = False
    invocation_kind: str = "command"
    directories: tuple[str, ...] = ()


def shell_c_argument(tokens: Sequence[str]) -> str | None:
    target = shell_execution_target(tokens)
    return target[1] if target is not None and target[0] == "command" else None


def shell_execution_target(tokens: Sequence[str]) -> tuple[str, str] | None:
    target = shell_execution_target_index(tokens)
    return (target[0], tokens[target[1]]) if target is not None else None


def shell_execution_target_index(tokens: Sequence[str]) -> tuple[str, int] | None:
    if not tokens or (name := tokens[0].rsplit("/", 1)[-1]) not in _SHELL_TOKENS:
        return None
    command = False
    stdin = False
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if token == "-":
            return None
        if not token.startswith(("-", "+")):
            break
        if token.startswith("--"):
            if name != "bash":
                return None
            if token in {"--rcfile", "--init-file"}:
                if index + 1 >= len(tokens):
                    return None
                index += 2
                continue
            if token not in {"--noprofile", "--norc", "--posix", "--restricted", "--verbose", "--login", "--debugger"}:
                return None
        else:
            for option in token[1:]:
                if option == "c" and token[0] == "-":
                    command = True
                elif option == "s":
                    stdin = token[0] == "-"
                elif option in {"o", "O"}:
                    if option == "O" and name != "bash":
                        return None
                    if index + 1 >= len(tokens):
                        return None
                    index += 1
                elif option not in ("abefhkmnptuvxBCEHPTilrD" if name == "bash" else "abefhimnuvxl"):
                    return None
        index += 1
    if index >= len(tokens) or stdin and not command:
        return None
    return ("command" if command else "script", index)


def resolve_execution_segment(tokens: list[str], *, runtime_options: bool = False) -> ExecutionSegment:
    if runtime_options:
        invocation = resolve_runtime_invocation(tokens)
        return ExecutionSegment(
            invocation.tokens,
            invocation.kind != "unresolved",
            invocation_kind=invocation.kind,
            directories=invocation.directories,
        )
    index = skip_env_assignments(tokens, 0)
    is_agent_toolkit_script = False
    while index < len(tokens):
        token = tokens[index]
        if token in {"env", "sudo", "timeout"}:
            options = {"env": _ENV_OPTIONS, "sudo": _SUDO_OPTIONS, "timeout": _TIMEOUT_OPTIONS}[token]
            command_index = _skip_prefix_options(tokens, index + 1, options)
            if command_index is None:
                return ExecutionSegment((), False)
            index = command_index
            if token == "timeout" and index < len(tokens) and _TIMEOUT_DURATION_RE.match(tokens[index]):
                index += 1
            continue
        if token == "exec":
            if index + 1 == len(tokens) or tokens[index + 1].startswith("-"):
                break
            index += 1
            continue
        if token in _EXEC_PREFIX_WITHOUT_OPTIONS:
            index += 1
            continue
        if token == "uv":
            uv_index = resolve_uv_execution_index(tokens, index)
            if uv_index is None:
                return ExecutionSegment((), False)
            if uv_index == index:
                break
            is_agent_toolkit_script = is_agent_toolkit_script_invocation(tokens, index, uv_index)
            index = uv_index
            continue
        if is_python_token(token) and index + 1 < len(tokens) and tokens[index + 1] == "-m":
            index += 2
            continue
        break
    if index >= len(tokens) or tokens[index].startswith("-"):
        return ExecutionSegment((), False)
    return ExecutionSegment(tuple(tokens[index:]), True, is_agent_toolkit_script)


def _skip_prefix_options(tokens: list[str], start: int, options: _PrefixOptions) -> int | None:
    index = start
    while index < len(tokens):
        token = tokens[index]
        if ENV_ASSIGN_PATTERN.match(token) or token == "-":
            index += 1
        elif token == "--":
            return skip_env_assignments(tokens, index + 1)
        elif token.startswith("--"):
            name, has_value, _ = token.partition("=")
            if name in options.long_flags:
                index += 1
            elif name in options.long_valued:
                index += 1 if has_value else 2
            else:
                return None
        elif token.startswith("-"):
            consumed = _short_option_width(token, options)
            if consumed is None:
                return None
            index += consumed
        else:
            return index
    return index


def _short_option_width(token: str, options: _PrefixOptions) -> int | None:
    for position, letter in enumerate(token[1:], start=1):
        if letter in options.short_flags:
            continue
        if letter in options.short_valued:
            return 1 if position + 1 < len(token) else 2
        return None
    return 1


def skip_env_assignments(tokens: list[str], start: int) -> int:
    i = start
    while i < len(tokens) and ENV_ASSIGN_PATTERN.match(tokens[i]):
        i += 1
    return i
