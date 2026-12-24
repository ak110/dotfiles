import collections
import dataclasses
import os
import pathlib
import typing

import psutil

_ACCESS_DENIED = object()
_CODEX_LABEL_SUBCOMMANDS = frozenset({"app-server", "exec", "exec-server", "mcp-server", "remote-control"})
_NODE_EXECUTABLE_NAMES = frozenset({"node", "nodejs"})

_TERMINATED_STATUSES = frozenset({psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD})
_MANAGED_DAEMON_FLAG = "--managed-daemon"
_UPDATE_LOOP_ARGUMENTS = ("app-server", "daemon", "pid-update-loop")

CodexRole = typing.Literal["session", "managed-daemon", "update-loop"]


@dataclasses.dataclass(frozen=True)
class CodexProcess:
    pid: int
    label: str
    role: CodexRole
    executable: str | None = None
    identified: bool = True

    started_at: float | None = None


def codex_processes() -> tuple[CodexProcess, ...]:
    windows = os.name == "nt"
    owner = psutil.Process().username() if windows else os.getuid()
    owner_attribute = "username" if windows else "uids"
    candidates: list[tuple[int, typing.Any, str, CodexRole, str | None, bool, float | None]] = []
    attributes = ["name", "exe", "cmdline", owner_attribute]

    for listed in psutil.process_iter():
        try:
            process = psutil.Process(listed.pid)
            info = process.as_dict(attributes, ad_value=_ACCESS_DENIED)
        except psutil.NoSuchProcess, psutil.ZombieProcess:
            continue
        process_owner = info.get("username") if windows else getattr(info.get("uids"), "real", None)
        if process_owner != owner:
            continue
        cmdline, name_value, exe_value = info.get("cmdline"), info.get("name"), info.get("exe")
        cmdline_items = cmdline if isinstance(cmdline, (list, tuple)) else []
        cmdline_values = [value for value in cmdline_items if isinstance(value, str)]
        name = name_value if isinstance(name_value, str) else ""
        exe = exe_value if isinstance(exe_value, str) else ""
        executable_values = [value for value in (name, exe, *cmdline_values[:1]) if value]
        argument_values = [value for value in cmdline_values[1:] if value]
        entry_point = cmdline_values[1] if len(cmdline_values) >= 2 and _is_node_executable(name, exe) else ""
        unidentified = not executable_values and not argument_values
        codex = any(_is_codex_process_value(value) for value in executable_values) or _is_codex_argument_value(entry_point)
        if not unidentified and not codex:
            continue
        # Windowsのpsutilは状態と親PIDを1件ごとに全プロセスの一覧から引くため、Codexの候補に限って取得する。
        # pyfltr: allow-comment(外部制約)
        try:
            info.update(process.as_dict(["status", "ppid", "create_time"], ad_value=_ACCESS_DENIED))
        except psutil.NoSuchProcess, psutil.ZombieProcess:
            continue
        if info.get("status") in _TERMINATED_STATUSES:
            continue
        started = created if isinstance(created := info.get("create_time"), float) else None
        if unidentified:
            candidates.append((process.pid, info.get("ppid"), f"pid {process.pid}", "session", None, False, started))
        else:
            arguments = cmdline_values[2:] if _is_codex_argument_value(entry_point) else cmdline_values[1:]
            role = _process_role(arguments)
            label = _process_label(name, exe, cmdline_values, process.pid)
            if role == "managed-daemon" and label.endswith(" app-server"):
                label = f"{label} {_MANAGED_DAEMON_FLAG}"
            candidates.append((process.pid, info.get("ppid"), label, role, exe or None, True, started))
    daemon_pids = {pid for pid, _, _, role, _, _, _ in candidates if role == "managed-daemon"}
    return tuple(
        CodexProcess(
            pid, label, "managed-daemon" if role == "session" and ppid in daemon_pids else role, exe, identified, started
        )
        for pid, ppid, label, role, exe, identified, started in candidates
    )


def running_codex_processes() -> tuple[str, ...]:
    """更新ループは管理daemonの停止後も残るが、plugin実体と診断ログDBを参照しない。 pyfltr: allow-comment(外部制約)"""
    return tuple(process.label for process in codex_processes() if process.role != "update-loop")


def _process_role(arguments: list[str]) -> CodexRole:
    if tuple(arguments[: len(_UPDATE_LOOP_ARGUMENTS)]) == _UPDATE_LOOP_ARGUMENTS:
        return "update-loop"
    if arguments[:1] == ["app-server"] and _MANAGED_DAEMON_FLAG in arguments[1:]:
        return "managed-daemon"
    return "session"


def _process_label(name: str, exe: str, cmdline_values: list[str], pid: int) -> str:
    candidates = (_executable_name(value) for value in (name, exe, cmdline_values[0] if cmdline_values else ""))
    executable = next((candidate for candidate in candidates if candidate), "")
    if not executable:
        return f"pid {pid}"
    if len(cmdline_values) >= 2 and cmdline_values[1] in _CODEX_LABEL_SUBCOMMANDS:
        return f"{executable} {cmdline_values[1]}"
    return executable


def _executable_name(value: str) -> str:
    if not value:
        return ""
    return pathlib.PurePosixPath(value.replace("\\", "/")).name.removesuffix(".exe")


def format_running_processes(labels: tuple[str, ...]) -> str:
    counts = collections.Counter(labels)
    return ", ".join(f"{label} ({count}件)" for label, count in sorted(counts.items()))


def _is_codex_process_value(value: str) -> bool:
    normalized = value.replace("\\", "/").lower()
    stem = _executable_name(normalized)
    return stem == "codex" or stem.startswith("codex-") or "@openai/codex" in normalized


def _is_node_executable(name: str, exe: str) -> bool:
    return any(_executable_name(value.replace("\\", "/").lower()) in _NODE_EXECUTABLE_NAMES for value in (name, exe))


def _is_codex_argument_value(value: str) -> bool:
    return "@openai/codex" in value.replace("\\", "/").lower()
