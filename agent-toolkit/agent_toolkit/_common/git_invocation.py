from __future__ import annotations

import dataclasses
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


@dataclasses.dataclass(frozen=True)
class CommitWithTimeoutArguments:
    """`commit-with-timeout`の`--`より後の引数を分けた結果。  pyfltr: allow-comment"""

    repository: str | None
    timeout: str
    commit_arguments: tuple[str, ...]


def parse_commit_with_timeout(arguments: Sequence[str]) -> CommitWithTimeoutArguments | None:
    """`commit-with-timeout`の引数を、commit先・時間上限・commitの引数に分ける。

    受け付けるのは`-C <パス>`と`--timeout <秒>`（`--timeout=<秒>`）を任意の順に1回ずつ並べ、
    `--`の後にcommitの引数を続けた形だけで、
    それ以外はNoneを返す。実行側（`run_commit.py`）とhookが同じ関数で分け、両者が受け付ける形を一致させる。
    pyfltr: allow-comment
    """
    repository: str | None = None
    timeout: str | None = None
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            if timeout is None:
                return None
            return CommitWithTimeoutArguments(repository, timeout, tuple(arguments[index + 1 :]))
        if token == "-C" and repository is None and index + 1 < len(arguments):
            repository = arguments[index + 1]
            index += 2
            continue
        if token == "--timeout" and timeout is None and index + 1 < len(arguments):
            timeout = arguments[index + 1]
            index += 2
            continue
        if token.startswith("--timeout=") and timeout is None:
            timeout = token.removeprefix("--timeout=")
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
        parts = parse_commit_with_timeout(tokens[4:])
        return () if parts is None or parts.repository is None else ("-C", parts.repository)
    return tuple(tokens[1 : len(tokens) - len(parsed[1]) - 1])


def git_subcommand_tokens(segment: ExecutionSegment) -> tuple[str, tuple[str, ...]] | None:
    if not segment.resolved or not segment.tokens:
        return None
    tokens = segment.tokens

    if is_atk_command(tokens) and tokens[1:4] == ("run-script", "commit-with-timeout", "--"):
        parts = parse_commit_with_timeout(tokens[4:])
        return None if parts is None else ("commit", parts.commit_arguments)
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
