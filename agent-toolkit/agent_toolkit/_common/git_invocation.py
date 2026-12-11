from __future__ import annotations

import pathlib
from collections.abc import Iterable, Sequence

from agent_toolkit._common.shell_segments import ExecutionSegment
from agent_toolkit._common.shell_tokens import is_atk_command

GLOBAL_OPTIONS_WITH_VALUE: frozenset[str] = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--config-env",
        "--list-cmds",
    }
)


_GLOBAL_OPTIONS_WITHOUT_VALUE: frozenset[str] = frozenset(
    {
        "--no-pager",
        "-p",
        "--paginate",
        "--bare",
        "--no-replace-objects",
        "--literal-pathspecs",
        "--glob-pathspecs",
        "--noglob-pathspecs",
        "--icase-pathspecs",
        "--no-optional-locks",
        "--exec-path",
        "--html-path",
        "--man-path",
        "--info-path",
        "--help",
        "--version",
    }
)


def _atk_commit_parts(arguments: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """`commit-with-timeout`の`--`までのオプションを、Gitの全体オプション（`-C <パス>`）とcommitの引数に分ける。

    受け付けるのは`-C <パス>`と`--timeout <秒>`（`--timeout=<秒>`）を任意の順に並べた形で、それ以外の並びはNoneを返す。
    pyfltr: allow-comment
    """
    git_options: tuple[str, ...] = ()
    index = 0
    seen: set[str] = set()
    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            return (git_options, tuple(arguments[index + 1 :])) if "--timeout" in seen else None
        if token in {"-C", "--timeout"} and token not in seen and index + 1 < len(arguments):
            if token == "-C":
                git_options = ("-C", arguments[index + 1])
            seen.add(token)
            index += 2
            continue
        if token.startswith("--timeout=") and "--timeout" not in seen:
            seen.add("--timeout")
            index += 1
            continue
        return None
    return None


def git_global_options(segment: ExecutionSegment) -> tuple[str, ...] | None:
    """Gitの呼び出しのサブコマンドより前の全体オプション。

    `atk run-script commit-with-timeout`では、commit先の指定を`("-C", <パス>)`として返す（指定が無ければ空）。
    Gitの呼び出しでなければNone。  pyfltr: allow-comment
    """
    parsed = git_subcommand_tokens(segment)
    if parsed is None:
        return None
    tokens = segment.tokens
    if is_atk_command(tokens):
        parts = _atk_commit_parts(tokens[4:])
        return () if parts is None else parts[0]
    return tuple(tokens[1 : len(tokens) - len(parsed[1]) - 1])


def git_subcommand_tokens(segment: ExecutionSegment) -> tuple[str, tuple[str, ...]] | None:
    if not segment.resolved or not segment.tokens:
        return None
    tokens = segment.tokens

    if is_atk_command(tokens) and tokens[1:4] == ("run-script", "commit-with-timeout", "--"):
        parts = _atk_commit_parts(tokens[4:])
        return None if parts is None else ("commit", parts[1])
    if pathlib.PurePath(tokens[0]).name != "git":
        return None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if not token.startswith("-"):
            return token, tuple(tokens[index + 1 :])
        if token in GLOBAL_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if token in _GLOBAL_OPTIONS_WITHOUT_VALUE or "=" in token:
            index += 1
            continue
        return None
    return None


_GIT_COMMIT_VALUE_OPTIONS = frozenset(
    {
        "-m",
        "--message",
        "-F",
        "--file",
        "-C",
        "--reuse-message",
        "-c",
        "--reedit-message",
        "--author",
        "--date",
        "--cleanup",
        "-t",
        "--template",
        "--trailer",
        "--fixup",
        "--squash",
        "--pathspec-from-file",
    }
)


def git_commit_options(arguments: Sequence[str]) -> Iterable[tuple[str, str | None]]:
    tokens = iter(arguments)
    for token in tokens:
        if token == "--":
            break
        if token.startswith("--"):
            option, separator, value = token.partition("=")
            yield option, value if separator else next(tokens, None) if option in _GIT_COMMIT_VALUE_OPTIONS else None
        elif token.startswith("-") and len(token) > 1:
            for position, char in enumerate(token[1:], 1):
                option = "-" + char
                if option in _GIT_COMMIT_VALUE_OPTIONS:
                    yield option, token[position + 1 :] or next(tokens, None)
                    break
                if char in "Su":
                    yield option, token[position + 1 :] or None
                    break
                yield option, None
        else:
            yield token, None
