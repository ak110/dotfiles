from __future__ import annotations

import asyncio
import datetime
import logging
import pathlib
import uuid
from typing import Any, Literal, TypedDict

import filelock
lazy import psutil

from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import LaunchKind
from agent_toolkit._common import process_scan, process_tree
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import DiagnosticTail

_INITIALIZATION_STDERR_LIMIT_CHARS = 4000


_INITIALIZATION_MESSAGE_LIMIT = 20


_INITIALIZATION_MESSAGE_SUMMARY_LIMIT_CHARS = 200


_DEBUG_LOG_DIR_NAME = "delegate-debug"


_DEBUG_LOG_BYTES = 64 * 1024 * 1024
_LOG = logging.getLogger("agent-toolkit.agents-server.claude")


type _Stage = Literal[
    "created", "creating_client", "connecting", "connected", "query_sent", "receiving_messages", "initialized"
]


class _PublicDiagnostic(TypedDict):
    stage: _Stage
    received_message_types: dict[str, int]
    received_messages: list[str]
    child_pid: int | None
    child_processes: list[str]
    debug_file: str | None
    stderr: str
    exception_type: str | None
    exception_body: str | None


class _InitializationDiagnostic:
    """Claude SDK初期化の到達段階と、件数と長さに上限を設けた観測値を保持する。

    初期化の上限に達した時の診断へ、受信したメッセージを識別できる要約と委譲先が起動した子プロセスの一覧を含める。
    型別の件数だけではどのメッセージで止まったかを区別できず、入れ子起動したサーバープロセスの残留も観測できないためである。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(self) -> None:
        self.stage: _Stage = "created"
        self.init_received = False
        self.received_message_types: dict[str, int] = {}
        self.received_messages: list[str] = []
        self.child_pid: int | None = None
        self.child_process: psutil.Process | None = None
        self.debug_file: str | None = None
        self._stderr = DiagnosticTail(_INITIALIZATION_STDERR_LIMIT_CHARS, unit="chars")
        self.exception_type: str | None = None
        self.exception_body: str | None = None
        self.mcp_recovery_task: asyncio.Task[None] | None = None

    def capture_stderr(self, text: str) -> None:
        self._stderr.feed(text)

    @property
    def stderr(self) -> str:
        return self._stderr.excerpt().text

    def capture_client(self, client: Any) -> None:
        transport = getattr(client, "_transport", None)
        process = getattr(transport, "_process", None)
        pid = getattr(process, "pid", None)
        self.child_pid = pid if isinstance(pid, int) else None
        if self.child_pid is not None:
            try:
                self.child_process = psutil.Process(self.child_pid)
            except psutil.NoSuchProcess:
                self.child_process = None

    def record_message(self, message: Any) -> None:
        name = _message_name(message)
        self.received_message_types[name] = self.received_message_types.get(name, 0) + 1
        if len(self.received_messages) < _INITIALIZATION_MESSAGE_LIMIT:
            self.received_messages.append(f"{name}: {_message_summary(message)}")

    def record_exception(self, error: BaseException) -> None:
        self.exception_type = type(error).__name__
        self.exception_body = str(error) or self.exception_type

    async def public_async(self) -> _PublicDiagnostic:
        children = await run_file_operation(_describe_child_processes, self.child_pid)
        return self.public(child_processes=children)

    def public(self, *, child_processes: list[str] | None = None) -> _PublicDiagnostic:
        return {
            "stage": self.stage,
            "received_message_types": dict(sorted(self.received_message_types.items())),
            "received_messages": list(self.received_messages),
            "child_pid": self.child_pid,
            "child_processes": _describe_child_processes(self.child_pid) if child_processes is None else child_processes,
            "debug_file": self.debug_file,
            "stderr": self.stderr.strip(),
            "exception_type": self.exception_type,
            "exception_body": self.exception_body,
        }


def _message_summary(message: Any) -> str:
    for attribute in ("subtype", "hook_event_name", "event", "name"):
        value = getattr(message, attribute, None)
        if isinstance(value, str) and value:
            return value[:_INITIALIZATION_MESSAGE_SUMMARY_LIMIT_CHARS]
    return repr(message)[:_INITIALIZATION_MESSAGE_SUMMARY_LIMIT_CHARS]


def _describe_child_processes(pid: int | None) -> list[str]:
    if pid is None:
        return []
    children: list[str] = []
    try:
        task_dir = pathlib.Path(f"/proc/{pid}/task")
        child_pids = {
            int(child) for task in task_dir.iterdir() for child in (task / "children").read_text(encoding="utf-8").split()
        }
    except OSError, ValueError:
        return []
    for child_pid in sorted(child_pids):
        try:
            children.append(process_tree.describe(psutil.Process(child_pid)))
        except psutil.Error, OSError:
            continue
    return children


def _owned_runtime_processes(
    root: psutil.Process | None,
    known: tuple[psutil.Process, ...] = (),
    *,
    pins: process_tree.ProcessIdentityPins | None = None,
) -> list[psutil.Process]:
    owned = dict.fromkeys((*known, *((root,) if root is not None else ())))
    for parent in tuple(owned):
        try:
            if pins is not None and not pins.retain(parent):
                continue
            if parent.is_running():
                children = process_scan.descendants_of(parent)
                owned.update(dict.fromkeys(children if pins is None else [child for child in children if pins.retain(child)]))
        except psutil.NoSuchProcess:
            continue
    return list(owned)


def _prepare_debug_file(launch_kind: LaunchKind) -> pathlib.Path | None:
    directory = _state_paths.state_dir() / _DEBUG_LOG_DIR_NAME
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _LOG.warning(
            "診断ログの保存先を準備できません。デバッグ指定なしで再開します。"
            "%sがディレクトリかと書込権限・空き容量を確認してください: %s",
            directory,
            exc,
        )
        return None
    _prune_debug_logs(directory)
    stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S%f")
    return directory / f"{stamp}-{uuid.uuid4().hex}-{launch_kind}.log"


def debug_lock(path: pathlib.Path) -> filelock.BaseFileLock:
    return filelock.FileLock(path.with_suffix(".active"), timeout=0, thread_local=False)


def finish_debug_log(path: pathlib.Path, lock: filelock.BaseFileLock, failed: bool) -> None:
    try:
        try:
            if failed and path.exists():
                path.with_suffix(".failed").touch()
                if path.stat().st_size > _DEBUG_LOG_BYTES:
                    with path.open("rb") as stream:
                        stream.seek(-_DEBUG_LOG_BYTES, 2)
                        tail = stream.read()
                    atomic_write(path, tail)
        finally:
            lock.release()
        path.with_suffix(".active").unlink(missing_ok=True)
        _prune_debug_logs(path.parent)
    except OSError as error:
        _LOG.warning("診断ログを整理できません: %s", error)


def _prune_debug_logs(directory: pathlib.Path) -> None:
    closed: list[tuple[bool, float, pathlib.Path, int]] = []
    for path in directory.glob("*.log"):
        try:
            active = path.with_suffix(".active")
            if active.exists():
                with debug_lock(path):
                    pass
                active.unlink(missing_ok=True)
            stat = path.stat()
            marker = path.with_suffix(".failed")
            failed_at = marker.stat().st_mtime if marker.exists() else None
            closed.append((failed_at is not None, failed_at or stat.st_mtime, path, max(1, stat.st_size)))
        except filelock.Timeout, FileNotFoundError:
            continue
        except OSError as error:
            _LOG.warning("診断ログを確認できません: %s", error)
    remaining = _DEBUG_LOG_BYTES
    for _failed, _mtime, path, size in sorted(closed, reverse=True):
        if size <= remaining:
            remaining -= size
            continue
        try:
            path.unlink(missing_ok=True)
            path.with_suffix(".failed").unlink(missing_ok=True)
        except OSError as error:
            _LOG.warning("古い診断ログを整理できません: %s", error)


def _message_name(message: Any) -> str:
    return message.__class__.__name__
