"""Claudeの初期化診断とCLIプロセスの観測。"""

from __future__ import annotations

# Codexだけを使う場合はClaude Agent SDKを読み込まない。
import asyncio
import datetime
import logging
import pathlib
from typing import Any, Literal, TypedDict

lazy import psutil

from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import LaunchKind
from agent_toolkit._common import process_scan, process_tree
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.diagnostic_redaction import DiagnosticTail

_INITIALIZATION_STDERR_LIMIT_CHARS = 4000


_INITIALIZATION_MESSAGE_LIMIT = 20


_INITIALIZATION_MESSAGE_SUMMARY_LIMIT_CHARS = 200


# 委譲先CLIの診断ログを置く場所と、自動削除の対象を決める保持世代数。
_DEBUG_LOG_DIR_NAME = "delegate-debug"


_DEBUG_LOG_RETENTION = 20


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
    """Claude SDK初期化の到達段階と、件数と長さに上限を設けた観測値を保持する。  pyfltr: allow-comment

    初期化の上限に達した時の診断へ、受信したメッセージを識別できる要約と委譲先が起動した子プロセスの一覧を含める。
    型別の件数だけではどのメッセージで止まったかを区別できず、入れ子起動したサーバープロセスの残留も観測できないためである。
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
    """委譲先プロセスが起動した子プロセスをPIDと実行ファイル名で列挙する。

    `/proc`を持たない実行環境や、列挙の途中で終了したプロセスでは、その分を空として扱う。
    診断の付随情報であり、取得できないことを初期化の失敗として扱わない。pyfltr: allow-comment
    """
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
    logger = logging.getLogger("agent-toolkit.agents-server.claude")
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning(
            "診断ログの保存先を準備できません。debug指定なしで再開します。"
            "%sがディレクトリかと書込権限・空き容量を確認してください: %s",
            directory,
            exc,
        )
        return None
    existing: list[tuple[float, pathlib.Path]] = []
    try:
        for path in directory.glob("*.log"):
            try:
                existing.append((path.stat().st_mtime, path))
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.warning("診断ログを整理できません。%sの読取権限を確認してください: %s", path, exc)
    except OSError as exc:
        logger.warning("診断ログの一覧を取得できません。%sの読取権限を確認してください: %s", directory, exc)
    existing.sort(key=lambda item: item[0])
    for _mtime, stale in existing[: max(0, len(existing) - _DEBUG_LOG_RETENTION + 1)]:
        try:
            stale.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("古い診断ログを整理できません。%sの削除権限を確認してください: %s", stale, exc)
    stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S%f")
    return directory / f"{stamp}-{launch_kind}.log"


def rename_debug_file_for_session(debug_file: pathlib.Path, session_id: str, launch_kind: LaunchKind) -> pathlib.Path:
    """診断ログの名前がsession識別子を持つ形へ改名し、確定後の絶対パスを返す。

    委譲先CLIが対象ファイルを開いたまま改名する。改名できない実行環境では元の名前を保ち、
    session識別子との対応は終了時の結果の`debugFile`から解決する。
    """
    stamp = debug_file.name.split("-", 1)[0]
    renamed = debug_file.with_name(f"{stamp}-{session_id}-{launch_kind}.log")
    try:
        debug_file.rename(renamed)
    except OSError:
        return debug_file
    return renamed


def _message_name(message: Any) -> str:
    return message.__class__.__name__
