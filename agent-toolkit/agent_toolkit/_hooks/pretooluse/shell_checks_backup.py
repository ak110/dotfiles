"""別ホストの一時ルートは手元から解決できないため、パスの要素に`managed-temp`を含むかで一時領域を判定する。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import os
import pathlib
import re

lazy from agent_toolkit._common.bash_invocations import STATIC_UNKNOWN, extract_bash_effects
lazy from agent_toolkit._common.shell_cwd import CwdResolution, bash_invocation_cwds
lazy from agent_toolkit._hooks.notice import _WARN_TAG
lazy from agent_toolkit._hooks.notice_text import BACKUP_COPY_OUTSIDE_TEMP
lazy from agent_toolkit._hooks.pretooluse.file_reads import read_regular_text
lazy from agent_toolkit._hooks.pretooluse.notices import _llm_notice

_COPY_COMMANDS = frozenset({"cp", "mv", "install"})
_VALUED_OPTIONS = frozenset({"-S", "--suffix", "-m", "--mode", "-o", "--owner", "-g", "--group"})
_BACKUP_NAME = re.compile(r"\.bak|\.orig|backup", re.IGNORECASE)
_STDIN_SHELLS = frozenset({"bash", "sh", "dash", "zsh", "ksh"})
_STDIN_POWERSHELLS = frozenset({"pwsh", "powershell", "pwsh.exe", "powershell.exe"})
_SCRIPT_SIZE_LIMIT = 1 << 20


def _destination(tokens: tuple[str, ...]) -> tuple[int, str] | None:
    operands: list[tuple[int, str]] = []
    index = 1
    options_ended = False
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if options_ended or not token.startswith("-") or token == "-":
            operands.append((index - 1, token))
        elif token == "--":
            options_ended = True
        elif token in {"-t", "--target-directory"}:
            return (index, tokens[index]) if index < len(tokens) else None
        elif token.startswith("--target-directory="):
            return index - 1, token.partition("=")[2]
        elif token.startswith("-t") and not token.startswith("--"):
            return index - 1, token[2:]
        elif token in _VALUED_OPTIONS:
            index += 1
    return operands[-1] if len(operands) >= 2 else None


def _directory_is_unknown(path: str) -> bool:
    directory, _, name = path.rstrip("/").rpartition("/")
    return STATIC_UNKNOWN in directory or not directory and name.startswith(STATIC_UNKNOWN)


def _is_backup_outside_temp(path: str, position: CwdResolution) -> bool:
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if not _BACKUP_NAME.search(name):
        return False
    if not path.startswith(("/", STATIC_UNKNOWN)):
        if position.unresolved_expression is not None:
            return False
        path = os.path.normpath(f"{position.path}/{path}") if position.resolved else path
    return "managed-temp" not in re.split(r"[/\\]", path)


def _local_backup_copy(command: str, cwd: str = "") -> bool:
    for invocation, position in bash_invocation_cwds(command, cwd):
        tokens = invocation.variable_tokens
        if not tokens or pathlib.PurePosixPath(tokens[0]).name not in _COPY_COMMANDS:
            continue
        if (found := _destination(tokens)) is None:
            continue
        index, destination = found
        home = getattr(invocation.segment.tokens[index], "unquoted", "").startswith("~")
        if _directory_is_unknown(destination[int(home) :]):
            continue
        if _is_backup_outside_temp(destination, position):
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


def _read_script(path: str, cwd: str) -> str | None:
    # `~`は構文の解析では展開しない不明な語になる。 pyfltr: allow-comment(判断の理由)
    target = pathlib.Path(re.sub(rf"^{STATIC_UNKNOWN}(?=/)", "~", path)).expanduser()
    if not target.is_absolute() and cwd:
        target = pathlib.Path(cwd) / target
    return read_regular_text(target, _SCRIPT_SIZE_LIMIT, errors="replace")


def _remote_scripts(command: str, cwd: str) -> list[str]:
    scripts: list[str] = []
    for invocation in extract_bash_effects(command):
        tokens = invocation.variable_tokens
        if not tokens or pathlib.PurePosixPath(tokens[0]).name != "ssh" or not _reads_script_from_stdin(tokens):
            continue
        if invocation.stdin_text is not None:
            scripts.append(invocation.stdin_text)
        elif invocation.stdin_path is not None and (script := _read_script(invocation.stdin_path, cwd)) is not None:
            scripts.append(script)
    return scripts


def _warn_backup_copy_outside_temp(command: str, cwd: str = "") -> str | None:
    if _local_backup_copy(command, cwd) or any(_local_backup_copy(script) for script in _remote_scripts(command, cwd)):
        return _llm_notice(BACKUP_COPY_OUTSIDE_TEMP, tag=_WARN_TAG, subject=command)
    return None
