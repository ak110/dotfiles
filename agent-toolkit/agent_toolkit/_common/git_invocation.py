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


def git_subcommand_tokens(segment: ExecutionSegment) -> tuple[str, tuple[str, ...]] | None:
    if not segment.resolved or not segment.tokens:
        return None
    tokens = segment.tokens

    if is_atk_command(tokens) and tokens[1:4] == ("run-script", "commit-with-timeout", "--"):
        arguments = tokens[4:]
        if len(arguments) >= 3 and arguments[0] == "--timeout" and arguments[2] == "--":
            return "commit", arguments[3:]
        if len(arguments) >= 2 and arguments[0].startswith("--timeout=") and arguments[1] == "--":
            return "commit", arguments[2:]
        return None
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
