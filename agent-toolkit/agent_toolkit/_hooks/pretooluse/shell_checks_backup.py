"""一時領域の外へ退避の複製を作るコマンドの検査。

手元のコマンドに加え、`ssh … bash -s < <ファイル>`などで別ホストへ渡すスクリプトの中身も調べる。
別ホストの一時rootは手元から解決できないため、パスの要素に`managed-temp`を含むかで一時領域を判定する。  pyfltr: allow-comment
"""

from __future__ import annotations

import os
import pathlib
import re
import shlex

lazy from agent_toolkit._common.bash_invocations import STATIC_UNKNOWN, extract_bash_invocations, is_unknown_word
lazy from agent_toolkit._common.heredocs import heredoc_bodies, mask_heredoc_bodies
lazy from agent_toolkit._common.shell_cwd import CwdResolution, bash_invocation_cwds
lazy from agent_toolkit._hooks.notice import _WARN_TAG
lazy from agent_toolkit._hooks.notice_text import BACKUP_COPY_OUTSIDE_TEMP
lazy from agent_toolkit._hooks.pretooluse.notices import _llm_notice

_COPY_COMMANDS = frozenset({"cp", "mv", "install"})
_VALUED_OPTIONS = frozenset({"-S", "--suffix", "-m", "--mode", "-o", "--owner", "-g", "--group"})
_BACKUP_NAME = re.compile(r"\.bak|\.orig|backup", re.IGNORECASE)
_STDIN_SHELLS = frozenset({"bash", "sh", "dash", "zsh", "ksh"})
_STDIN_POWERSHELLS = frozenset({"pwsh", "powershell", "pwsh.exe", "powershell.exe"})
_COMMAND_SEPARATORS = frozenset({"|", "||", "&&", ";", "&", "\n"})
_SCRIPT_SIZE_LIMIT = 1 << 20


def _destination(tokens: tuple[str, ...]) -> str | None:
    operands: list[str] = []
    index = 1
    options_ended = False
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if options_ended or not token.startswith("-") or token == "-":
            operands.append(token)
        elif token == "--":
            options_ended = True
        elif token in {"-t", "--target-directory"}:
            return tokens[index] if index < len(tokens) else None
        elif token.startswith("--target-directory="):
            return token.partition("=")[2]
        elif token.startswith("-t") and not token.startswith("--"):
            return token[2:]
        elif token in _VALUED_OPTIONS:
            index += 1
    return operands[-1] if len(operands) >= 2 else None


def _is_backup_outside_temp(path: str, position: CwdResolution) -> bool:
    if is_unknown_word(path):
        # 変数の値が一時領域を指すかを読めないため、案内どおりの操作まで警告しない。  # pyfltr: allow-comment
        return False
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if not _BACKUP_NAME.search(name):
        return False
    if not path.startswith(("/", STATIC_UNKNOWN)):
        if position.unresolved_expression is not None:
            # 移動先を読めない相対パスは、変数の書込先と同じく警告しない。  # pyfltr: allow-comment
            return False
        path = os.path.normpath(f"{position.path}/{path}") if position.resolved else path
    return "managed-temp" not in re.split(r"[/\\]", path)


def _local_backup_copy(command: str, cwd: str = "") -> bool:
    for invocation, position in bash_invocation_cwds(command, cwd):
        tokens = invocation.variable_tokens
        if not tokens or pathlib.PurePosixPath(tokens[0]).name not in _COPY_COMMANDS:
            continue
        if (destination := _destination(tokens)) is not None and _is_backup_outside_temp(destination, position):
            return True
    return False


def _reads_script_from_stdin(tokens: tuple[str, ...]) -> bool:
    words = " ".join(tokens[1:]).split()
    for index, word in enumerate(words):
        name = pathlib.PurePosixPath(word).name
        rest = words[index + 1 :]
        if name in _STDIN_SHELLS:
            return "-c" not in rest and (not rest or "-s" in rest)
        if name.lower() in _STDIN_POWERSHELLS:
            return not rest or "-" in rest
    return False


def _runs_ssh_stdin_shell(simple_command: str) -> bool:
    invocations = extract_bash_invocations(simple_command)
    tokens = invocations[-1].static_tokens if invocations else ()
    return bool(tokens) and pathlib.PurePosixPath(tokens[0]).name == "ssh" and _reads_script_from_stdin(tokens)


def _stdin_script_paths(command: str) -> list[str]:
    lexer = shlex.shlex(mask_heredoc_bodies(command).replace("\\\n", " "), posix=True, punctuation_chars=";&|<>")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = False
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    groups: list[list[str]] = [[]]
    separators: list[str] = []
    for token in tokens:
        if token in _COMMAND_SEPARATORS:
            separators.append(token)
            groups.append([])
        else:
            groups[-1].append(token)
    paths: list[str] = []
    for position, group in enumerate(groups):
        arguments = [token for index, token in enumerate(group) if token != "<" and (index == 0 or group[index - 1] != "<")]
        if not arguments or not _runs_ssh_stdin_shell(shlex.join(arguments)):
            continue
        paths.extend(group[index + 1] for index, token in enumerate(group[:-1]) if token == "<")
        previous = groups[position - 1] if position else []
        if position and separators[position - 1] == "|" and previous[:1] == ["cat"] and len(previous) == 2:
            paths.append(previous[1])
    return paths


def _read_script(path: str, cwd: str) -> str | None:
    target = pathlib.Path(path).expanduser()
    if not target.is_absolute() and cwd:
        target = pathlib.Path(cwd) / target
    try:
        if target.stat().st_size > _SCRIPT_SIZE_LIMIT:
            return None
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _heredoc_feeds_ssh_shell(command: str, operator_start: int) -> bool:
    line_start = command.rfind("\n", 0, operator_start)
    while line_start > 0 and command[line_start - 1] == "\\":
        line_start = command.rfind("\n", 0, line_start - 1)
    return _runs_ssh_stdin_shell(command[line_start + 1 : operator_start])


def _remote_scripts(command: str, cwd: str) -> list[str]:
    scripts = [script for path in _stdin_script_paths(command) if (script := _read_script(path, cwd)) is not None]
    scripts.extend(
        command[body.start : body.end]
        for body in heredoc_bodies(command)
        if _heredoc_feeds_ssh_shell(command, body.operator_start)
    )
    return scripts


def _warn_backup_copy_outside_temp(command: str, cwd: str = "") -> str | None:
    if _local_backup_copy(command, cwd) or any(_local_backup_copy(script) for script in _remote_scripts(command, cwd)):
        return _llm_notice(BACKUP_COPY_OUTSIDE_TEMP, tag=_WARN_TAG, subject=command, removable_cause=True)
    return None
