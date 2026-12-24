from __future__ import annotations

import itertools
import pathlib
import re
import shlex
import warnings
lazy from collections.abc import Sequence

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import shell_file_reads
lazy from agent_toolkit._common.bash_invocations import (
    BashInvocation,
    captured_in,
    extract_bash_effects,
    is_readable,
    is_upstream,
)
lazy from agent_toolkit._common.bash_tokens import STATIC_UNKNOWN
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


"""gitは`-c`の設定値やpagerから実行するため含め、検索語として安全な`git grep`・`git log`の位置は後段の判定が扱う。
pyfltr: allow-comment(外部制約)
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


def _runs_arguments(name: str, tokens: Sequence[str]) -> bool:
    if name in _ARGUMENT_EXECUTORS or is_python_token(name):
        return not shell_file_reads.arguments_are_data(tokens)
    if name in _STANDALONE_LAUNCHERS:
        return True
    if name in _SUBCOMMAND_LAUNCHERS:
        return not _LAUNCH_ARGUMENTS.isdisjoint(tokens[1:])

    return name == "rg" and any(token == "--pre" or token.startswith("--pre=") for token in tokens[1:])


_USAGE_ARGUMENTS = frozenset({("--help",), ("-h",), ("--version",), ("-V",)})
_PARENT_PID_RE = re.compile(rf"[1-9]\d+|{STATIC_UNKNOWN}")
_KILL_NAMES = frozenset({"pkill", "killall"})
_SCRIPT_RUNNERS = frozenset({"bash", "dash", "ksh", "sh", "zsh", "ssh"})
_LANGUAGE_RUNNERS = frozenset({"awk", "deno", "gawk", "lua", "mawk", "node", "perl", "php", "ruby"})
_INPUT_RUNNERS = frozenset({".", "at", "batch", "crontab", "source"})
_SED_LINES_RE = re.compile(r"(?:\d+|\$)(?:,(?:\d+|\$))?p")
_DATA_COMMANDS = frozenset({"atk", "cat", "echo", "egrep", "fgrep", "gh", "grep", "printf", "rg", "tee"})
_LANGUAGE_KILL_RE = re.compile(
    r"(?:system|popen|run|call|check_call|check_output|Popen|exec\w*|spawn\w*)"
    r"\(\s*(?:[\[(]\s*)?[bfru]?['\"`](?:\S*/)?(?:pkill|killall)\b"
    r"|['\"]-c['\"]\s*,\s*[bfru]?['\"][^'\"]*\b(?:pkill|killall)\b"
)
_LANGUAGE_STRING = r"\"\"\".*?\"\"\"|\'\'\'.*?\'\'\'|\"(?:[^\"\\]|\\.)*\"|\'(?:[^\'\\]|\\.)*\'|`[^`]*`"
_LANGUAGE_CALL_RE = re.compile(
    r"(?:system|popen|run|call|check_call|check_output|Popen|exec\w*|spawn\w*)\(\s*(?:\w+\s*=\s*)?"
    rf"(?P<arguments>[\[(]?\s*(?:[bfru]*(?:{_LANGUAGE_STRING})[\s,]*[\[(]?\s*)+)",
    re.DOTALL,
)
_SED_KILL_RE = re.compile(r"(?:^|[\s\d$/;{,])e\s+(?:\S*/)?(?:pkill|killall)\b")


def _name(item: BashInvocation) -> str:
    return pathlib.PurePosixPath(item.variable_tokens[0]).name if item.variable_tokens else ""


def _has_unknown_name(item: BashInvocation) -> bool:
    return STATIC_UNKNOWN in _name(item)


def _may_run_input(item: BashInvocation) -> bool:
    tokens = item.variable_tokens
    name = _name(item)
    if not tokens or name == "git" or name == "sed" and len(tokens) == 3 and _SED_LINES_RE.fullmatch(tokens[2]):
        return False
    return (
        _has_unknown_name(item)
        or name in _INPUT_RUNNERS
        or tokens[0].startswith(("./", "../"))
        or _runs_arguments(name, tokens)
    )


def _written_files(item: BashInvocation, items: Sequence[BashInvocation]) -> list[str]:
    files = [target for target in item.variable_outputs[:1] if isinstance(target, str) and target != "/dev/null"]
    for other in items:
        if _name(other) == "tee" and is_upstream(item, other):
            files.extend(value for value in other.variable_tokens[1:] if not value.startswith("-"))
    return [pathlib.PurePosixPath(path).name for path in files]


def _language_may_kill(code: str) -> bool:
    if _LANGUAGE_KILL_RE.search(code):
        return True
    for call in _LANGUAGE_CALL_RE.finditer(code):
        words = [
            word[3:-3] if word.startswith(('"""', "'''")) else word[1:-1]
            for word in re.findall(_LANGUAGE_STRING, call["arguments"], re.DOTALL)
        ]
        if _may_kill_by_pattern(words[0] if len(words) == 1 else shlex.join(words)):
            return True
    return False


def _text_may_kill(text: str, runner: BashInvocation) -> bool:
    names = {pathlib.PurePosixPath(token).name for token in runner.variable_tokens}
    if names.isdisjoint(_SCRIPT_RUNNERS) and any(name in _LANGUAGE_RUNNERS or is_python_token(name) for name in names):
        return _language_may_kill(text)
    return _may_kill_by_pattern(text)


def _output_may_run(item: BashInvocation, text: str, items: Sequence[BashInvocation]) -> bool:
    files = _written_files(item, items)
    if not (item.output_pipe or item.captured or files):
        return False
    for other in items:
        if other is item or not other.variable_tokens:
            continue
        if any(scope in item.cwd_scope for scopes in other.token_substitutions for scope in scopes) and _name(other) == "git":
            subcommand = git_subcommand_tokens(other.segment)
            if subcommand is None or subcommand[0] not in {"commit", "tag"}:
                return True
        reached = (
            item.captured or is_upstream(item, other) or any(name in word for name in files for word in other.variable_tokens)
        )
        if reached and _may_run_input(other) and _text_may_kill(text, other):
            return True
    return False


def _kills_only_known_children(item: BashInvocation) -> bool:
    """`pkill -P <PID>`と使い方の表示は、パターンに一致した他者のプロセスへ届かない。
    pyfltr: allow-comment(判断の理由)
    """
    tokens = item.variable_tokens
    if _name(item) != "pkill":
        return False
    return tuple(tokens[1:]) in _USAGE_ARGUMENTS or any(
        option in {"-P", "--parent"} and not scopes and _PARENT_PID_RE.fullmatch(value)
        for (option, _), (value, scopes) in itertools.pairwise(zip(tokens[1:], item.token_substitutions[1:], strict=True))
    )


def _git_may_kill(item: BashInvocation) -> bool:
    subcommand = git_subcommand_tokens(item.segment)
    if subcommand is None:
        return True
    name, arguments = subcommand
    tokens = item.variable_tokens
    arguments = tokens[len(tokens) - len(arguments) :] if arguments else ()
    if name not in {"commit", "grep", "log", "tag"} or any(
        _PROCESS_KILL_BY_PATTERN_RE.search(token) for token in tokens[: len(tokens) - len(arguments)]
    ):
        return True
    if name in {"commit", "tag"}:
        return False
    safe_indices = (
        _git_grep_literal_pattern_indices(arguments) if name == "grep" else _git_log_literal_search_indices(arguments)
    )
    return any(_PROCESS_KILL_BY_PATTERN_RE.search(token) and index not in safe_indices for index, token in enumerate(arguments))


def _document_may_kill(item: BashInvocation, items: Sequence[BashInvocation]) -> bool:
    text = item.stdin_text
    if text is None or not _PROCESS_KILL_BY_PATTERN_RE.search(text):
        return False
    if item.stdin_expands:
        text = re.sub(r"\\([$`\\])", r"\1", text)
    return _may_run_input(item) and _text_may_kill(text, item) or _output_may_run(item, text, items)


def _may_kill(item: BashInvocation, items: Sequence[BashInvocation]) -> bool:
    tokens = item.variable_tokens
    if not tokens:
        return False
    if _kills_only_known_children(item):
        return False
    if _PROCESS_KILL_BY_PATTERN_RE.search(tokens[0]) and (_name(item) in _KILL_NAMES or not tokens[0].startswith("/")):
        return True
    if _document_may_kill(item, items):
        return True
    arguments = tokens[1:]
    if not any(_PROCESS_KILL_BY_PATTERN_RE.search(token) for token in arguments):
        return False
    name = _name(item)
    if name == "git":
        return _git_may_kill(item)
    if any(pathlib.PurePosixPath(token).name in _SCRIPT_RUNNERS for token in tokens):
        return any(_may_kill_by_pattern(token) for token in arguments)
    if name == "sed":
        return any(_SED_KILL_RE.search(token) for token in arguments)
    if is_python_token(name) or name in {"deno", "node"}:
        return any(_language_may_kill(token) for token in arguments)
    if _has_unknown_name(item) or _runs_arguments(name, tokens):
        return True
    if name in _DATA_COMMANDS and not (name == "gh" and "ssh" in tokens):
        return _output_may_run(item, " ".join(arguments), items)
    return any(_process_kill_command_shaped(token) for token in arguments)


def _may_kill_by_pattern(command: str) -> bool:
    if _PROCESS_KILL_BY_PATTERN_RE.search(command) is None:
        return False
    items = extract_bash_effects(command)
    return not is_readable(command) or any(_may_kill(item, items) for item in items)


def _check_bash_process_kill_by_pattern(command: str) -> str | None:
    """判定は、語の出現ではなく、語が実行され得る位置にあるかで行う（`_may_kill`）。
    形ごとの許可を足して誤遮断を直す方式は、列挙外の正常な形が必ず誤遮断になるため、同じ種類の誤遮断を繰り返した。
    許可リストへ戻さず、実行位置の列挙を直すこと。 pyfltr: allow-comment(判断の理由)
    """
    return _block_notice(PROCESS_OWNER_NOT_CONFIRMED, check=Check.OWNER) if _may_kill_by_pattern(command) else None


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
    """Bashツールのコマンドはラッパーのシェルが引数として受け取るため、`pgrep -f`はそのシェルのコマンド行にも一致する。
    パターンがコマンド本文に一致する場合は、自身を囲むシェルを必ず検出する。
    この結果で待機するループ（`until ! pgrep -f X`、`kill -0 $(pgrep -f X)`）は終わらない（2026年11月12日、待機ループ
    が自身に一致して最長38分残った事例を複数観測した）。
    一覧を見るだけなら自分の行が混じっても害がないため、ループの条件と`kill`の引数にある時だけ警告する。
    pyfltr: allow-comment(判断の理由)
    """
    if "pgrep" not in command:
        return None
    if any(_matches_itself(item, command) for item in _loop_conditions_and_kill_arguments(extract_bash_effects(command))):
        return _llm_notice(PROCESS_SEARCH_MATCHES_SELF, tag="warn")
    return None


def _loop_conditions_and_kill_arguments(items: Sequence[BashInvocation]) -> list[BashInvocation]:
    found: list[BashInvocation] = []
    variables: dict[str, list[BashInvocation]] = {}
    for item in items:
        variables.update((binding.name, captured_in(binding.scopes, items)) for binding in item.bindings)
        names = {pathlib.PurePosixPath(token).name for token in item.variable_tokens}
        if _name(item) == "read":
            variables[item.variable_tokens[-1]] = [source for source in items if is_upstream(source, item)]
        if item.loop_condition:
            found.append(item)
        if _name(item) == "kill" or "kill" in names and not names.isdisjoint({"sudo", "doas", "xargs"}):
            found.extend(captured_in((scope for scopes in item.token_substitutions for scope in scopes), items))
            found.extend(source for source in items if is_upstream(source, item))
            for name in item.references:
                found.extend(variables.get(name, ()))
    return found


def _matches_itself(item: BashInvocation, command: str) -> bool:
    if not item.execution_known or not item.arguments_known or _name(item) != "pgrep":
        return False
    pattern = _pgrep_full_pattern(item.segment.tokens)
    # pgrepのEREにあるPOSIXの文字クラス（`[[:alpha:]]`）はPythonの正規表現と解釈が異なる。
    # 単一引用符はラッパーの引用で別の文字列へ置き換わり、本文に一致しても実際のコマンド行に一致しない。
    # pyfltr: allow-comment(外部制約)
    if pattern is None or "[:" in pattern or "'" in pattern:
        return False
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return re.search(pattern, command) is not None
    except re.error:
        return False
