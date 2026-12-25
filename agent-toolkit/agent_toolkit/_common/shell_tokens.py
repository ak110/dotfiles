from __future__ import annotations

import pathlib
from collections.abc import Sequence


class ShellWord(str):
    unquoted: str

    def __new__(cls, value: str, *, unquoted: str) -> ShellWord:  # noqa: PYI034
        word = super().__new__(cls, value)
        word.unquoted = unquoted
        return word


ATK_POSIX = "atk"
ATK_POWERSHELL = "atk.ps1"
ATK_BATCH = "atk.cmd"
ATK_EXECUTABLE = "atk.exe"
ATK_LAUNCHER_NAMES = (ATK_POSIX, ATK_POWERSHELL, ATK_BATCH, ATK_EXECUTABLE, "atk.py")
ATK_SHELL_TOOLS = frozenset({"Bash", "PowerShell"})


def is_atk_command(tokens: Sequence[str]) -> bool:
    return bool(tokens) and pathlib.PurePosixPath(tokens[0].replace("\\", "/")).name in ATK_LAUNCHER_NAMES


def is_agents_wait_command(tokens: Sequence[str]) -> bool:
    return is_atk_command(tokens) and is_agents_wait_arguments(tokens[1:])


def is_agents_wait_arguments(arguments: Sequence[str]) -> bool:
    return tuple(arguments[:2]) == ("agents", "wait") and {"-h", "--help"}.isdisjoint(arguments)


AGENTS_START_OPERATIONS = frozenset({"start", "start_submit", "start_status"})


def agents_start_operation(tokens: Sequence[str]) -> str | None:
    if len(tokens) < 3 or not is_atk_command(tokens) or tokens[1] != "agents":
        return None
    operation = tokens[2].replace("-", "_")
    shown = not {"-h", "--help", "--schema"}.isdisjoint(tokens[3:])
    return operation if operation in AGENTS_START_OPERATIONS and not shown else None


def is_agents_exit_session_command(tokens: Sequence[str]) -> bool:
    if len(tokens) < 2 or not is_atk_command(tokens) or tokens[1] != "agents-exit-session":
        return False
    match tuple(tokens[2:]):
        case ():
            return True
        case ("--repo", path):
            return bool(path) and not path.startswith("-")
        case (option,):
            return option.startswith("--repo=") and bool(option.partition("=")[2])
        case _:
            return False
