from __future__ import annotations

import pathlib
lazy from collections.abc import Iterable, Sequence

lazy from agent_toolkit._common.bash_invocations import extract_bash_invocations
lazy from agent_toolkit._common.output_policy import GUIDANCE_STATE, guidance_text
lazy from agent_toolkit._common.session_state import read_state
lazy from agent_toolkit._hooks.notice import _WARN_TAG, stage_delivery
lazy from agent_toolkit._hooks.pretooluse.notices import _llm_notice
lazy from agent_toolkit._hooks.pretooluse.shell_checks_git import (
    _GIT_GREP_PATTERN_FILE_OPTIONS,
    _GIT_GREP_PATTERN_OPTIONS,
    git_subcommand_tokens,
)

_GIT_GREP_VALUED_OPTIONS = frozenset(
    {"-A", "-B", "-C", "-m", "--after-context", "--before-context", "--context", "--max-count", "--max-depth", "--threads"}
)


_GIT_GREP_SHORT_FLAGS = frozenset("EFGPivwahnHIlLczonqrsuVpWN")


def _bundled_search_value_option(token: str, *, command: str) -> tuple[str, str] | None:
    if not token.startswith("-") or token.startswith("--"):
        return None
    if command == "git":
        valued, flags = "efABCm", _GIT_GREP_SHORT_FLAGS
    elif command == "rg":
        valued, flags = "efmABCdgGtMTrjE", "zsFivxUPSawL.ubhnN0opqHIclV"
    else:
        valued, flags = "efmABCDd", "EFGPiwxzsvVbnHhoqaIrRLlcTZU0123456789"
    for position, char in enumerate(token[1:], 1):
        if char in valued:
            return "-" + char, token[position + 1 :]
        if char not in flags:
            return None
    return None


def _git_grep_argument_layout(arguments: Sequence[str]) -> tuple[set[int], int | None, int | None]:
    indices: set[int] = set()
    pattern_seen = False
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            break
        short = _bundled_search_value_option(token, command="git")
        if short is not None:
            option, attached = short
            pattern_seen |= option in {"-e", "-f"}
            if not attached:
                index += 1
            if option == "-e" and index < len(arguments):
                indices.add(index)
            index += 1
            continue
        if token.startswith("-") and not token.startswith("--") and not set(token[1:]) <= _GIT_GREP_SHORT_FLAGS:
            return indices, None, None
        option_name = token.split("=", 1)[0]
        if option_name in _GIT_GREP_PATTERN_OPTIONS:
            pattern_seen = True
            if "=" in token:
                indices.add(index)
            elif index + 1 < len(arguments):
                index += 1
                indices.add(index)
        elif option_name in _GIT_GREP_PATTERN_FILE_OPTIONS:
            pattern_seen = True
            if "=" not in token:
                index += 1
        elif option_name in _GIT_GREP_VALUED_OPTIONS:
            if "=" not in token:
                index += 1
        elif not token.startswith("-") and not pattern_seen:
            pattern_seen = True
            indices.add(index)
        index += 1
    if index >= len(arguments):
        return indices, None, None
    if pattern_seen:
        return indices, index, index
    pattern_index = index + 1
    if pattern_index >= len(arguments):
        return indices, None, index
    indices.add(pattern_index)
    separator = next((i for i in range(pattern_index + 1, len(arguments)) if arguments[i] == "--"), None)
    return indices, separator, index


_OPTION_TERMINATOR_PATTERN_COMMANDS = frozenset({"rg", "grep", "egrep", "fgrep"})


_OPTION_TERMINATOR_PATTERN_OPTIONS = frozenset({"-e", "--regexp", "-f", "--file"})


_SEARCH_VALUE_OPTIONS = frozenset(
    {
        "--after-context",
        "--before-context",
        "--context",
        "--max-count",
        "--group-separator",
        "--label",
        "--binary-files",
        "--directories",
        "--devices",
        "--include",
        "--exclude",
        "--exclude-from",
        "--exclude-dir",
        "--in",
        "--in0",
        "--pre",
        "--pre-glob",
        "--dfa-size-limit",
        "--encoding",
        "--engine",
        "--max-bytes",
        "--regex-size-limit",
        "--threads",
        "--glob",
        "--glob-not",
        "--iglob",
        "--ignore-file",
        "--max-depth",
        "--maxdepth",
        "--max-filesize",
        "--type",
        "--type-not",
        "--type-add",
        "--type-clear",
        "--colors",
        "--context-separator",
        "--field-context-separator",
        "--field-match-separator",
        "--hostname-bin",
        "--hyperlink-format",
        "--max-columns",
        "--path-separator",
        "--replace",
        "--sort",
        "--sortr",
        "--generate",
    }
)


_OPTION_TERMINATOR_GIT_SUBCOMMANDS = frozenset({"log", "diff", "show", "grep"})


def _options_after_terminator(arguments: Sequence[str], *, excluded: Iterable[int] = ()) -> list[str]:
    if "--" not in arguments:
        return []
    skip = set(excluded)
    start = list(arguments).index("--") + 1
    return [
        token
        for index, token in enumerate(arguments)
        if index >= start and index not in skip and token.startswith("-") and token != "-"
    ]


def _pattern_command_slot(arguments: Sequence[str], *, command: str) -> set[int]:
    pattern_seen = False
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            return set(range(index + 1 if pattern_seen else index + 2))
        option, separator, _value = token.partition("=")
        short = _bundled_search_value_option(token, command=command)
        if short is not None:
            pattern_seen |= short[0] in {"-e", "-f"}
            if not short[1]:
                index += 1
        elif option in _OPTION_TERMINATOR_PATTERN_OPTIONS:
            pattern_seen = True
            if not separator:
                index += 1
        elif not separator and (option in _SEARCH_VALUE_OPTIONS or (command == "rg" and option == "--color")):
            index += 1
        elif not token.startswith("-") or token == "-":
            pattern_seen = True
        index += 1
    return set(range(len(arguments)))


def _check_bash_option_after_terminator(command: str, session_id: str, actor: str) -> str | None:
    """`--`の後ろはすべてデータとして扱われるため、後ろへ置いた`--glob`などは`rg`・`grep`系・`git grep`では存在しないパ
    スとして失敗し、`git log`・`git diff`・`git show`ではエラーを出力せずにパス指定として扱われ、誤った結果を返す。
    pyfltr: allow-comment(外部制約)
    """
    for invocation in extract_bash_invocations(command):
        segment = invocation.segment
        if not segment.resolved or not segment.tokens:
            continue
        name = pathlib.PurePath(segment.tokens[0]).name
        if name in _OPTION_TERMINATOR_PATTERN_COMMANDS:
            arguments = list(segment.tokens[1:])
            found = _options_after_terminator(arguments, excluded=_pattern_command_slot(arguments, command=name))
            label = name
        else:
            subcommand = git_subcommand_tokens(segment)
            if subcommand is None or subcommand[0] not in _OPTION_TERMINATOR_GIT_SUBCOMMANDS:
                continue
            arguments = list(subcommand[1])
            excluded: set[int] = set()
            if subcommand[0] == "grep":
                pattern_indices, separator, terminator = _git_grep_argument_layout(arguments)
                excluded = pattern_indices | ({separator} if separator is not None else set())
                excluded.update(range(terminator + 1 if terminator is not None else len(arguments)))
            found = _options_after_terminator(arguments, excluded=excluded)
            label = f"git {subcommand[0]}"
        if not found:
            continue
        name = "search_options"
        template, first = guidance_text(read_state(session_id), actor, name)
        body, _, fix = template.format(label=label, count=len(found), options="、".join(found)).partition("\n")
        text = _llm_notice(body, fix=fix, tag=_WARN_TAG, subject=command)
        if first:
            stage_delivery(text, session_id, GUIDANCE_STATE, actor, name)
        return text
    return None
