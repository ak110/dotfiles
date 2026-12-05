"""プロセス終了コマンドの所有権保護と、自身に一致するプロセス検索の遮断。"""

from __future__ import annotations

import pathlib
import re
import warnings
lazy from collections.abc import Sequence

lazy from agent_toolkit._common import shell_file_reads
lazy from agent_toolkit._common.bash_invocations import (
    _bash_substitution,
    extract_bash_invocations,
    heredoc_substitution_commands,
)
lazy from agent_toolkit._common.shell_segments import extract_execution_segments, split_bash_segments
lazy from agent_toolkit._common.shell_tokens import split_words
lazy from agent_toolkit._common.uv_arguments import is_python_token
lazy from agent_toolkit._hooks.notice_text import (
    PROCESS_LOOP_REQUEST_FROM_AGENT,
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
                _, end = _bash_substitution(segment, start)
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
    if subcommand is None or subcommand[0] not in {"grep", "log"}:
        return True
    name, arguments = subcommand
    prefix = raw_tokens[: len(raw_tokens) - len(arguments)]
    if any(_PROCESS_KILL_BY_PATTERN_RE.search(token) for token in prefix):
        return True
    safe_indices = (
        _git_grep_literal_pattern_indices(arguments) if name == "grep" else _git_log_literal_search_indices(arguments)
    )
    return any(
        (
            _PROCESS_KILL_BY_PATTERN_RE.search(token)
            or name == "grep"
            and token.startswith("-O")
            and _PROCESS_KILL_BY_PATTERN_RE.search(token[2:])
        )
        and index not in safe_indices
        for index, token in enumerate(arguments)
    )


def _runs_arguments(name: str, tokens: Sequence[str]) -> bool:
    if name in _ARGUMENT_EXECUTORS or is_python_token(name):
        return not shell_file_reads.arguments_are_data(tokens)
    if name in _STANDALONE_LAUNCHERS:
        return True
    if name in _SUBCOMMAND_LAUNCHERS:
        return not _LAUNCH_ARGUMENTS.isdisjoint(tokens[1:])

    return name == "rg" and any(token == "--pre" or token.startswith("--pre=") for token in tokens[1:])


def _has_unsafe_process_kill_match(segment: str) -> bool:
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
    if any(_process_kill_command_shaped(token) for token in arguments):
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
        return _block_notice(PROCESS_OWNER_NOT_CONFIRMED)
    return None


_PROCESS_LOOP_REQUESTS = "/api/process-loop/requests"
_HTTP_CLIENT = re.compile(
    r"\b(?:curl|wget|https?|httpie|xh|python[0-9.]*|node|deno|bun|fetch|requests|urllib|aiohttp|httpx|"
    r"Invoke-WebRequest|Invoke-RestMethod|iwr|irm|nc|ncat|socat)\b",
    re.IGNORECASE,
)


_PROCESS_LOOP_INBOX = re.compile(r"process-loop[/\\]+inbox")
_FILE_WRITER = re.compile(
    r"(?:>|\b(?:tee|cp|mv|install|rsync|ln|dd|touch|python[0-9.]*|node|deno|bun|perl|ruby|"
    r"Set-Content|Add-Content|Out-File|New-Item|Copy-Item|Move-Item)\b)",
    re.IGNORECASE,
)


def _check_bash_process_loop_request(command: str) -> str | None:
    """統括の受付（ユーザーの入力として扱う）へのエージェントの送信を遮断する。  pyfltr: allow-comment

    受付の経路は2つある。serveの`/api/process-loop/requests`へのHTTP送信と、受付箱`process-loop/inbox/`への直接の書き込みである。
    受付はブラウザーの`Sec-Fetch-Site: same-origin`も求めるが、ヘッダーを付けたHTTP送信は通るため、送信の手段をここで止める。
    受付箱のファイルは出所を持たず、置かれた受付箱からユーザーの入力と決まるため、受付箱へ書く手段も止める。
    パスを読むだけの検索（`rg`・`grep`）と一覧（`ls`）は送信・書き込みの手段を含まないので通す。
    """
    for source in (command, *heredoc_substitution_commands(command)):
        if _PROCESS_LOOP_REQUESTS in source and _HTTP_CLIENT.search(source.replace(_PROCESS_LOOP_REQUESTS, " ")):
            return _block_notice(PROCESS_LOOP_REQUEST_FROM_AGENT)
        if _PROCESS_LOOP_INBOX.search(source) and _FILE_WRITER.search(_PROCESS_LOOP_INBOX.sub(" ", source)):
            return _block_notice(PROCESS_LOOP_REQUEST_FROM_AGENT)
    return None


def process_loop_inbox_path(path: str) -> bool:
    return _PROCESS_LOOP_INBOX.search(path) is not None


def _has_process_kill_command(command: str) -> bool:
    segments = split_bash_segments(command)
    matching_segments = [segment for segment in segments if "pkill" in segment or "killall" in segment]
    return bool(matching_segments) and (
        any(_has_unsafe_process_kill_match(segment) for segment in matching_segments)
        or any(_expands_command_name(segment) for segment in segments)
    )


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
    この結果で待機するループ（`until ! pgrep -f X`、`kill -0 $(pgrep -f X)`）は終わらず、
    一覧の結果も自身を含んで誤る（2026年11月12日、待機ループが自身に一致して最長38分残った事例を複数観測した）。
    パターンを`[p]ytest`のように文字クラスで書けば自身に一致しないため、本文に一致しない場合は許可する。
    """
    if "pgrep" not in command:
        return None
    for invocation in extract_bash_invocations(command):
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
