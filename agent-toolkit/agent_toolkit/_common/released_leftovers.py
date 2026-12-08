"""解放した委譲先の登録に載ったCLIが、解放の後も生きているものを見つける。  pyfltr: allow-comment

管理サービスは保持期限か停止で委譲先の登録を解放し、登録に載ったCLIを止める。報告するのは保持期限で解放した登録だけとする。
止める経路に漏れがあると、CLIは管理サービスの子として残り、その世代の退役も妨げる。
ここでは登録の保存先を直接列挙し、解放した登録が記録したプロセスの同一性（pid・起動時刻・起動識別）と
生きているプロセスの同一性が一致するものだけを残りとして返す。
pidが生きているだけのもの（同じ親が起動した別の子にpidが再利用された場合を含む）と、
解放していない登録が使うプロセス（実行中のturn、所有が別の世代へ移った委譲先）は返さない。
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
from collections.abc import Iterator
from typing import Any

import psutil

from agent_toolkit._common import derived_index, process_identity, session_layout, session_registry
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.process_identity import ProcessIdentity, recorded_processes
from agent_toolkit._common.session_registry_state import released_identity


@dataclasses.dataclass(frozen=True)
class Leftover:
    session_id: str
    pid: int
    cwd: str | None
    server_instance: str | None
    """登録が記録した所有世代（管理サービスの起動単位）。  pyfltr: allow-comment"""
    released_reason: str
    released_at: str | None
    parent_pid: int | None


@dataclasses.dataclass(frozen=True)
class _Record:
    released_reason: str | None
    """解放していない登録は`None`。  pyfltr: allow-comment"""
    released_at: str | None
    server_instance: str | None
    cwd: str | None
    processes: tuple[ProcessIdentity, ...]
    """解放した登録は所有者を除いた実行プロセス、解放していない登録は使用中の全てのプロセス。  pyfltr: allow-comment"""


def released_leftovers(state_root: pathlib.Path | None = None) -> list[Leftover]:
    """解放した登録に載ったCLIのうち、同一性が一致して生きているものを返す。  pyfltr: allow-comment"""
    state_root = _state_paths.state_dir() if state_root is None else state_root
    records = derived_index.refreshed(
        state_root / "agents-server" / "released-processes-index.json",
        derived_index.code_version(__name__),
        _listed(session_registry.registry_directory(state_root)),
        _derive,
        _encode,
        _decode,
    )
    in_use: dict[int, list[ProcessIdentity]] = {}
    for record in records.values():
        if record.released_reason is None:
            for identity in record.processes:
                in_use.setdefault(identity.pid, []).append(identity)
    found: list[Leftover] = []
    for session_id, record in sorted(records.items()):
        if record.released_reason != "retention_expired":
            continue
        for identity in record.processes:
            if any(identity.compatible_with(other) for other in in_use.get(identity.pid, ())):
                continue
            try:
                process = psutil.Process(identity.pid)
                if not identity.matches(process) or process_identity.terminated(process):
                    continue
                parent_pid: int | None = process.ppid()
            except psutil.Error:
                continue
            found.append(
                Leftover(
                    session_id,
                    identity.pid,
                    record.cwd,
                    record.server_instance,
                    record.released_reason,
                    record.released_at,
                    parent_pid,
                )
            )
    return found


def _listed(directory: pathlib.Path) -> Iterator[tuple[str, pathlib.Path, list[int]]]:
    try:
        with os.scandir(directory) as listed:
            items = list(listed)
    except FileNotFoundError, NotADirectoryError:
        return
    for item in items:
        stem = item.name.removesuffix(".json")
        if stem == item.name or not session_layout.valid_session_id(stem):
            continue
        try:
            stat = item.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        yield stem, pathlib.Path(item.path), derived_index.identity(stat)


def _derive(_session_id: str, path: pathlib.Path) -> _Record | None:
    try:
        payload: Any = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except OSError, ValueError, RecursionError:
        return None
    if not isinstance(payload, dict):
        return None
    reason = payload.get("released_reason")
    if payload.get("version") == 3 and isinstance(reason, str) and not isinstance(payload.get("resume_claim"), dict):
        identity = released_identity(payload) or {}
        instance = payload.get("server_instance")
        released_at = payload.get("updated_at")
        return _Record(
            reason,
            released_at if isinstance(released_at, str) else None,
            instance if isinstance(instance, str) else None,
            identity.get("cwd"),
            recorded_processes(identity)[1:],
        )
    claim = payload.get("resume_claim")
    claimed = recorded_processes(claim) if isinstance(claim, dict) else ()
    return _Record(None, None, None, None, (*recorded_processes(payload), *claimed))


def _encode(record: _Record) -> list[Any]:
    return [
        record.released_reason,
        record.released_at,
        record.server_instance,
        record.cwd,
        [identity.payload() for identity in record.processes],
    ]


def _decode(fields: list[Any]) -> _Record:
    reason, released_at, instance, cwd, processes = fields
    return _Record(reason, released_at, instance, cwd, recorded_processes({"processes": processes}))
