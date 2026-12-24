"""プロセス終了コマンドの所有権保護と、自身に一致するプロセス検索の遮断。"""

from __future__ import annotations

import itertools
import pathlib
import re
import warnings
lazy from collections.abc import Sequence

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import shell_file_reads
lazy from agent_toolkit._common.bash_invocations import (
    extract_bash_invocations,
    heredoc_substitution_commands,
    is_unknown_word,
)
lazy from agent_toolkit._common.bash_tokens import bash_substitution
lazy from agent_toolkit._common.heredocs import mask_heredoc_bodies
lazy from agent_toolkit._common.shell_segments import extract_execution_segments, split_bash_segments
lazy from agent_toolkit._common.shell_tokens import split_words
lazy from agent_toolkit._common.uv_arguments import is_python_token
lazy from agent_toolkit._hooks.notice_text import (
    PROCESS_OWNER_NOT_CONFIRMED,
    PROCESS_SEARCH_MATCHES_SELF,
)
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice, _llm_notice
lazy from agent_toolkit._hooks.pretooluse.shell_checks_git import git_subcommand_tokens
lazy from agent_toolkit._hooks.pretooluse.shell_checks_search import (
    _PROCESS_KILL_BY_PATTERN_RE,
    _git_grep_literal_pattern_indices,
    _git_log_literal_search_indices,
)

# 区間の先頭にあって実行するコマンドの位置を後ろへずらす語（制御構文・グループ）。環境変数の代入も同様に除いて数える。
_SHELL_PREFIX_WORDS = frozenset({"(", "{", "!", "if", "then", "else", "elif", "while", "until", "do"})
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*=")


def _has_process_kill_substitution(segment: str) -> bool:
    quote: str | None = None
    escaped = False
    index = 0
    while index < len(segment):
        character = segment[index]
        index += 1
        if escaped:
            escaped = False
            continue
        if quote != "'" and character == "\\":
            escaped = True
            continue
        if quote == "'":
            if character == "'":
                quote = None
            continue
        start = index - 1
        if character == "`" or segment.startswith("$(", start) or quote is None and segment.startswith(("<(", ">("), start):
            try:
                _, end = bash_substitution(segment, start)
            except ValueError:
                return True
            if _PROCESS_KILL_BY_PATTERN_RE.search(segment[start:end]):
                return True
            index = end
            continue
        if quote == '"':
            if character == '"':
                quote = None
            continue
        if character in {"'", '"'}:
            quote = character
        elif character in "\n\r":
            return True
    return False


_ARGUMENT_EXECUTORS = frozenset(
    {
        "awk",
        "bash",
        "builtin",
        "busybox",
        "dash",
        "deno",
        "fish",
        "gawk",
        "git",
        "ksh",
        "lua",
        "mawk",
        "node",
        "perl",
        "php",
        "ruby",
        "sed",
        "sh",
        "zsh",
        "chroot",
        "command",
        "doas",
        "env",
        "eval",
        "exec",
        "find",
        "flock",
        "ionice",
        "nice",
        "nohup",
        "parallel",
        "script",
        "setsid",
        "ssh",
        "stdbuf",
        "strace",
        "su",
        "sudo",
        "time",
        "timeout",
        "unbuffer",
        "watch",
        "xargs",
    }
)


"""引数として受け取った語をプログラムとして実行し得るコマンド（ラッパー、シェル、インタプリタ、gitの設定値など）。

引数に終了コマンド名があれば実行位置と区別できない。gitは`-c`の設定値やpagerから実行するため含め、
検索語として安全な`git grep`・`git log`の位置は後段の判定が扱う。
"""


_STANDALONE_LAUNCHERS = frozenset({"bunx", "nsenter", "npx", "pipx", "screen", "tmux", "uvx"})


_SUBCOMMAND_LAUNCHERS = frozenset({"docker", "kubectl", "mise", "npm", "pnpm", "podman", "uv", "yarn"})
_LAUNCH_ARGUMENTS = frozenset({"--", "dlx", "exec", "run", "x"})


def _process_kill_command_shaped(token: str) -> bool:
    return any(
        token[match.end() : match.end() + 1].isspace()
        and (match.start() == 0 or token[match.start() - 1].isspace() or token[match.start() - 1] in ";&|(`'\"")
        for match in _PROCESS_KILL_BY_PATTERN_RE.finditer(token)
    )


def _command_position_tokens(tokens: Sequence[str]) -> Sequence[str]:
    index = 0
    while index < len(tokens) and (tokens[index] in _SHELL_PREFIX_WORDS or _ASSIGNMENT_RE.match(tokens[index])):
        index += 1
    return tokens[index:]


def _expands_command_name(segment: str) -> bool:
    try:
        tokens = _command_position_tokens(split_words(segment))
    except ValueError:
        return False
    return bool(tokens) and any(character in tokens[0] for character in "$`")


def _git_process_kill_match(segment: str, raw_tokens: Sequence[str]) -> bool:
    """`git`の区間で、語が検索語として安全な位置以外にあるかを返す。"""
    parsed_segments = extract_execution_segments(segment)
    if len(parsed_segments) != 1 or tuple(raw_tokens) != parsed_segments[0].tokens:
        return True
    subcommand = git_subcommand_tokens(parsed_segments[0])
    if subcommand is None or subcommand[0] not in {"commit", "grep", "log", "tag"}:
        return True
    name, arguments = subcommand
    if any(_PROCESS_KILL_BY_PATTERN_RE.search(token) for token in raw_tokens[: len(raw_tokens) - len(arguments)]):
        return True
    if name in {"commit", "tag"}:
        return False
    safe_indices = (
        _git_grep_literal_pattern_indices(arguments) if name == "grep" else _git_log_literal_search_indices(arguments)
    )
    return any(_PROCESS_KILL_BY_PATTERN_RE.search(token) and index not in safe_indices for index, token in enumerate(arguments))


def _script_without_documents(script: str) -> str:
    """別のシェルへ渡すスクリプトから文書を除き、文書の中で実行する置換を末尾へ加える。  pyfltr: allow-comment

    文書を実行し得る語（シェル・`ssh`・Python）が残る時は、文書も実行されるとみなして元のまま返す。
    """
    if "<<" not in script:
        return script
    remaining = mask_heredoc_bodies(script)
    names = [pathlib.PurePosixPath(word).name for word in _WORD_RE.findall(remaining)]
    if any(name in _SCRIPT_RUNNERS or is_python_token(name) for name in names):
        return script
    return "\n".join((remaining, *heredoc_substitution_commands(script)))


def _runs_arguments(name: str, tokens: Sequence[str]) -> bool:
    if name in _ARGUMENT_EXECUTORS or is_python_token(name):
        return not shell_file_reads.arguments_are_data(tokens)
    if name in _STANDALONE_LAUNCHERS:
        return True
    if name in _SUBCOMMAND_LAUNCHERS:
        return not _LAUNCH_ARGUMENTS.isdisjoint(tokens[1:])

    return name == "rg" and any(token == "--pre" or token.startswith("--pre=") for token in tokens[1:])


_USAGE_ARGUMENTS = frozenset({("--help",), ("-h",), ("--version",), ("-V",)})
_PARENT_PID_RE = re.compile(r"[1-9]\d+|\$[!$]|\$\w+|\$\{\w+\}")
_PRINT_COMMANDS = frozenset({"echo", "printf"})
_INPUT_RUNNERS = frozenset({".", "at", "batch", "crontab", "source"})
_SED_LINES_RE = re.compile(r"(?:\d+|\$)(?:,(?:\d+|\$))?p")
_DATA_COMMANDS = _PRINT_COMMANDS | {"atk", "egrep", "fgrep", "gh", "grep", "rg"}


def _may_run_output(segment: str) -> bool:
    try:
        tokens = _command_position_tokens(split_words(segment))
    except ValueError:
        return True
    if not tokens:
        return False
    command = tokens[0].strip("()")
    name = pathlib.PurePosixPath(command).name
    if name == "git" or name == "sed" and len(tokens) == 3 and tokens[1] == "-n" and _SED_LINES_RE.fullmatch(tokens[2]):
        return False
    return name in _INPUT_RUNNERS or command.startswith(("./", "../")) or _runs_arguments(name, tokens)


def _keeps_arguments_as_data(segment: str, name: str, segments: Sequence[str]) -> bool:
    if name not in _DATA_COMMANDS or name in _PRINT_COMMANDS and ">" in segment or name == "gh" and "ssh" in segment:
        return False
    return not any(other is not segment and _may_run_output(other) for other in segments)


def _kills_only_known_children(tokens: Sequence[str]) -> bool:
    """`pkill -P <PID>`と使い方の表示は、パターンに一致した他者のプロセスへ届かない。  pyfltr: allow-comment"""
    if pathlib.PurePosixPath(tokens[0]).name != "pkill":
        return False
    return tuple(tokens[1:]) in _USAGE_ARGUMENTS or any(
        option in {"-P", "--parent"} and (is_unknown_word(value) or _PARENT_PID_RE.fullmatch(value))
        for option, value in itertools.pairwise(tokens[1:])
    )


def _is_known_children_segment(segment: str) -> bool:
    try:
        tokens = _command_position_tokens(split_words(segment))
    except ValueError:
        return False
    return bool(tokens) and not _has_process_kill_substitution(segment) and _kills_only_known_children(tokens)


def _has_unsafe_process_kill_match(segment: str, segments: Sequence[str]) -> bool:
    try:
        raw_tokens = split_words(segment)
    except ValueError:
        return True
    if not raw_tokens:
        return False
    if _has_process_kill_substitution(segment):
        return True
    tokens = _command_position_tokens(raw_tokens)
    if not tokens or _PROCESS_KILL_BY_PATTERN_RE.search(tokens[0]):
        return bool(tokens)
    name = pathlib.PurePosixPath(tokens[0]).name
    arguments = tokens[1:]
    if name == "git":
        return _git_process_kill_match(segment, raw_tokens)
    if any(pathlib.PurePosixPath(token).name in _SCRIPT_RUNNERS for token in tokens):
        arguments = [_script_without_documents(token) for token in arguments]
    if any(_process_kill_command_shaped(token) for token in arguments) and not _keeps_arguments_as_data(
        segment, name, segments
    ):
        return True
    if not any(_PROCESS_KILL_BY_PATTERN_RE.search(token) for token in arguments):
        return False
    return _runs_arguments(name, tokens)


def _check_bash_process_kill_by_pattern(command: str) -> str | None:
    """`pkill`・`killall`等パターン指定によるプロセス終了をブロックする。

    対象の所有権を確認できないパターン一致の一括終了は他者のプロセスを停止する危険があるため禁止する。
    自身が起動して識別子（PID）を確認したプロセスに対する`kill <PID>`形式は対象外とする。
    判定は、語の出現ではなく、語が実行され得る位置にあるかで行う（`_has_unsafe_process_kill_match`）。
    形ごとの許可を足して誤遮断を直す方式は、列挙外の正常な形が必ず誤遮断になるため、同じ種類の誤遮断を繰り返した。
    許可リストへ戻さず、実行位置の列挙を直すこと。
    未知のラッパーへ語を独立した引数で渡す形は見逃すが、規範の保護が主であり、誤遮断を避けるため許容する。
    """
    if any(_has_process_kill_command(source) for source in (command, *heredoc_substitution_commands(command))):
        return _block_notice(PROCESS_OWNER_NOT_CONFIRMED, check=Check.OWNER)
    return None


def _has_process_kill_command(command: str) -> bool:
    segments = split_bash_segments(command)
    matching_segments = [
        segment
        for segment in segments
        if ("pkill" in segment or "killall" in segment) and not _is_known_children_segment(segment)
    ]
    return bool(matching_segments) and (
        any(
            pathlib.PurePosixPath(invocation.segment.tokens[0]).name in {"pkill", "killall"}
            and not _kills_only_known_children(invocation.segment.tokens)
            for invocation in extract_bash_invocations(command)
        )
        or any(_has_unsafe_process_kill_match(segment, segments) for segment in matching_segments)
        or any(_expands_command_name(segment) for segment in segments)
    )


_LEADING_WORD_RE = re.compile(r"(until|while|do|then|else|elif|if|!|\{|\(|[A-Za-z_]\w*=\S*)(?:\s+|(?<=\())")
_PGREP_VALUE_OPTIONS = frozenset(
    {
        "-d",
        "-g",
        "-G",
        "-P",
        "-s",
        "-t",
        "-u",
        "-U",
        "-F",
        "-O",
        "--delimiter",
        "--pgroup",
        "--group",
        "--parent",
        "--session",
        "--terminal",
        "--euid",
        "--uid",
        "--pidfile",
        "--older",
        "--ns",
        "--nslist",
        "--signal",
        "-r",
        "--runstates",
        "--cgroup",
        "--env",
    }
)


def _pgrep_full_pattern(tokens: Sequence[str]) -> str | None:
    full = False
    pattern: str | None = None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            pattern = tokens[index + 1] if index + 1 < len(tokens) else None
            break
        if token in {"-x", "--exact", "-v", "--inverse"}:
            return None
        if token in {"-f", "--full"}:
            full = True
        elif token in _PGREP_VALUE_OPTIONS:
            index += 1
        elif token.startswith("--") and "=" in token:
            pass
        elif token.startswith("-") and len(token) > 1:
            letters = token[1:]
            if any(f"-{letter}" in _PGREP_VALUE_OPTIONS for letter in letters) or "x" in letters or "v" in letters:
                return None
            full = full or "f" in letters
        elif pattern is None:
            pattern = token
        index += 1
    return pattern if full else None


def _check_bash_self_matching_pgrep(command: str) -> str | None:
    """パターンが自身のコマンド行に一致する`pgrep -f`について警告する。  pyfltr: allow-comment

    Bashツールのコマンドはラッパーのシェルが引数として受け取るため、`pgrep -f`はそのシェルのコマンド行にも一致する。
    パターンがコマンド本文に一致する場合は、自身を囲むシェルを必ず検出する。
    この結果で待機するループ（`until ! pgrep -f X`、`kill -0 $(pgrep -f X)`）は終わらない
    （2026年11月12日、待機ループが自身に一致して最長38分残った事例を複数観測した）。
    一覧を見るだけなら自分の行が混じっても害がないため、ループの条件と`kill`の引数にある時だけ警告する。
    パターンを`[p]ytest`のように文字クラスで書けば自身に一致しないため、本文に一致しない場合は許可する。
    """
    if "pgrep" not in command:
        return None
    for source in _loop_conditions_and_kill_arguments(command):
        if notice := _self_matching_pgrep(source, command):
            return notice
    return None


_COMMAND_PREFIX_RE = re.compile(
    r"(?:(?:\S*/)?(?:sudo|doas)\s+(?:-[ugCDhpRT]\s+\S+\s+|-\S+\s+)*"
    r"|(?:\S*/)?timeout\s+(?:-[ks]\s+\S+\s+|-\S+\s+)*\S+\s+"
    r"|(?:\S*/)?(?:env|command|exec|nohup|time)\s+(?:-\S+\s+|[A-Za-z_]\w*=\S*\s+)*)"
)
_FOR_RE = re.compile(r"for\s+(\w+)\s+in\s+(.*)", re.DOTALL)
_ASSIGNED_RE = re.compile(r"(?:(?:export|local|declare|readonly)\s+)?(\w+)=(.*)", re.DOTALL)
_READ_RE = re.compile(r"read\s+(?:-\w+\s+)*(\w+)")
_XARGS_KILL_RE = re.compile(r"xargs\s(?:.*[\s/])?kill(?:\s|$)", re.DOTALL)
_SHELL_NAMES = frozenset({"bash", "dash", "ksh", "sh", "zsh"})
_SCRIPT_RUNNERS = _SHELL_NAMES | {"ssh"}
_WORD_RE = re.compile(r"[\w./+-]+")


def _nested_script(command: str) -> str | None:
    """`bash -c`などへ渡した本文を返す。  pyfltr: allow-comment"""
    try:
        words = split_words(command)
    except ValueError:
        return None
    if not words or pathlib.PurePosixPath(words[0]).name not in _SHELL_NAMES:
        return None
    for index, word in enumerate(words[1:-1], 1):
        if re.fullmatch(r"-\w*c", word):
            return words[index + 1]
    return None


def _loop_conditions_and_kill_arguments(command: str) -> list[str]:
    """`until`・`while`の条件と、`kill`へ渡る値の出所を、制御語と前置きのコマンドを除いて返す。  pyfltr: allow-comment

    `kill`の引数のほか、`xargs kill`へのパイプと、`for`・代入・`read`の変数を経た値を含む。
    """
    found: list[str] = []
    variables: dict[str, list[str]] = {}
    pipeline: list[str] = []
    in_condition = False
    position = 0
    for segment in split_bash_segments(command):
        start = command.find(segment, position)
        if start >= 0:
            if command[position:start].strip() != "|":
                pipeline = []
            position = start + len(segment)
        rest = segment.strip()
        if rest.startswith("(") and rest.endswith(")"):
            found.extend(_loop_conditions_and_kill_arguments(rest[1:-1]))
            continue
        while (word := _LEADING_WORD_RE.match(rest)) is not None and "$(" not in word[0] and "`" not in word[0]:
            if word[1] in {"until", "while"}:
                in_condition = True
            elif word[1] == "do":
                in_condition = False
            rest = rest[word.end() :]
        if (prefix := _COMMAND_PREFIX_RE.match(rest)) is not None:
            rest = rest[prefix.end() :]
        if (script := _nested_script(rest)) is not None:
            found.extend(_loop_conditions_and_kill_arguments(script))
        if (loop := _FOR_RE.match(rest)) is not None:
            variables[loop[1]] = [f"echo {loop[2]}"]
        elif (assigned := _ASSIGNED_RE.match(rest)) is not None:
            variables[assigned[1]] = [f"echo {assigned[2]}"]
        elif (read := _READ_RE.match(rest)) is not None:
            variables[read[1]] = list(pipeline)
        if _XARGS_KILL_RE.match(rest):
            found.extend(pipeline)
        if pathlib.PurePosixPath(rest.partition(" ")[0]).name == "kill":
            found.append(rest)
            for name in re.findall(r"\$\{?(\w+)", rest):
                found.extend(variables.get(name, ()))
        elif in_condition:
            found.append(rest)
        pipeline.append(rest)
    return found


def _self_matching_pgrep(source: str, command: str) -> str | None:
    for invocation in extract_bash_invocations(source):
        tokens = invocation.segment.tokens
        if not invocation.arguments_known or not tokens or pathlib.PurePosixPath(tokens[0]).name != "pgrep":
            continue
        pattern = _pgrep_full_pattern(tokens)
        # pgrepのEREにあるPOSIXの文字クラス（`[[:alpha:]]`）はPythonの正規表現と解釈が異なる。
        # 単一引用符はラッパーの引用で別の文字列へ置き換わり、本文に一致しても実際のコマンド行に一致しない。
        # どちらも自己一致を確定できないため判定しない。
        if pattern is None or "[:" in pattern or "'" in pattern:
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                matches_itself = re.search(pattern, command) is not None
        except re.error:
            continue
        if matches_itself:
            return _llm_notice(PROCESS_SEARCH_MATCHES_SELF, tag="warn", removable_cause=True)
    return None
