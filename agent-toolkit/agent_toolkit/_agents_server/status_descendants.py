"""同じrootの状態ファイルを読み、書込主体の生存と、稼働中の子孫を持つsessionを求める。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import pathlib
import time
from typing import Any

from agent_toolkit._agents_server.shared_layout import (
    RESERVED_DIRECTORY_NAMES,
    list_root_session_ids,
    list_status_files,
    valid_session_id,
)
from agent_toolkit._common import session_registry, status_reader
from agent_toolkit._common.process_identity import ProcessPayload

_DESCENDANT_RESCAN_SECONDS = 1.0


def live_writer_holds_session(
    session_id: str,
    state_root: pathlib.Path | None = None,
    *,
    recorded_root: str | None = None,
) -> bool:
    cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=status_reader.HEARTBEAT_EXPIRY_SECONDS)

    def has_writer(root_session_id: str) -> bool:
        for path in list_status_files(root_session_id, state_root):
            entry = _read_live_status_file(path, cutoff)
            if entry is not None and any(child == session_id for child, _ in entry[1]):
                return True
        return False

    # 登録時と別のrootが保持している場合や、先行照会の後に反映された場合も従来の走査で検出する。pyfltr: allow-comment
    if (
        recorded_root is not None
        and valid_session_id(recorded_root)
        and recorded_root not in RESERVED_DIRECTORY_NAMES
        and has_writer(recorded_root)
    ):
        return True
    return any(has_writer(root_session_id) for root_session_id in list_root_session_ids(state_root))


def _writer_process_payload() -> ProcessPayload | None:
    process = session_registry.owner_process()
    return None if process is None else session_registry.process_payload(process)


def _held_by_other_live_writer(path: pathlib.Path) -> bool:
    try:
        payload = status_reader.read_payload(path)
    except OSError, UnicodeError, ValueError:
        return False
    writer = payload.get("writer_process")
    if not isinstance(writer, dict) or not status_reader.heartbeat_is_current(payload, status_reader.heartbeat_cutoff()):
        return False
    pid = writer.get("pid")
    create_time = writer.get("create_time")
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or not isinstance(create_time, (int, float))
        or isinstance(create_time, bool)
    ):
        return False
    identity = session_registry.ProcessIdentity(pid, float(create_time), writer.get("start_id"))
    owner = session_registry.owner_process()
    return (owner is None or not identity.compatible_with(owner)) and identity.exists()


type _ChildFile = tuple[datetime.datetime | None, str | None, list[tuple[str, str]]]


def _file_stamp(path: pathlib.Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class _DescendantFiles:
    def __init__(self, directory: pathlib.Path) -> None:
        self._directory = directory
        self._stamp: tuple[int, int, int, int] | None = None
        self._next_scan = 0.0
        self._paths: tuple[pathlib.Path, ...] = ()
        self._observed: dict[pathlib.Path, tuple[tuple[int, int, int, int], _ChildFile | None, int]] = {}

    def directory_stamp(self) -> tuple[int, int, int, int] | None:
        return _file_stamp(self._directory) if self._next_scan else None

    def note_own_write(self, before: tuple[int, int, int, int] | None) -> None:
        if before is not None and before == self._stamp:
            self._stamp = self.directory_stamp()

    def live_hosts(self, own_path: pathlib.Path, *, refresh_paths: bool = False) -> set[str]:
        now = time.monotonic()
        stamp = _file_stamp(self._directory)
        listed = refresh_paths or stamp != self._stamp or now >= self._next_scan
        if listed:
            self._paths = tuple(sorted(self._directory.glob("*.json")))
            paths = set(self._paths)
            self._observed = {path: cached for path, cached in self._observed.items() if path in paths}
            self._stamp = stamp
            self._next_scan = now + _DESCENDANT_RESCAN_SECONDS
        cutoff = status_reader.heartbeat_cutoff()
        now_ns = time.time_ns()
        children: dict[str, list[tuple[str, str]]] = {}
        topology_changed = False
        for path in self._paths:
            if path == own_path:
                continue
            file_stamp = _file_stamp(path)
            if file_stamp is None:
                topology_changed |= self._observed.pop(path, None) is not None
                continue
            cached = self._observed.get(path)
            if cached is not None and cached[0] == file_stamp and (cached[2] == 0 or now_ns < cached[2]):
                entry = cached[1]
            else:
                payload = _load_status_file(path)
                if payload is None:
                    self._observed.pop(path, None)
                    continue
                entry = _status_entry(payload)
                before = cached[1][1:] if cached is not None and cached[1] is not None else None
                after = entry[1:] if entry is not None else None
                topology_changed |= before != after
                sec = 1_000_000_000
                unstable_until = max((ns + sec for ns in file_stamp[-2:] if ns % sec == 0 and ns + sec > now_ns), default=0)
                self._observed[path] = file_stamp, entry, unstable_until
            if entry is not None:
                heartbeat, host, sessions = entry
                if host is not None and (heartbeat is None or heartbeat >= cutoff):
                    children.setdefault(host, []).extend(sessions)
        if topology_changed and not listed:
            return self.live_hosts(own_path, refresh_paths=True)
        return _live_hosts(children)


def _live_hosts(children: dict[str, list[tuple[str, str]]]) -> set[str]:
    live: set[str] = set()
    changed = True
    while changed:
        changed = False
        for host, entries in children.items():
            if host not in live and any(status == "running" or child in live for child, status in entries):
                live.add(host)
                changed = True
    return live


def _load_status_file(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        return status_reader.read_payload(path)
    except OSError, UnicodeError, ValueError:
        return None


def _read_live_status_file(path: pathlib.Path, cutoff: datetime.datetime) -> tuple[str | None, list[tuple[str, str]]] | None:
    entry = _status_entry(_load_status_file(path))
    if entry is None or (entry[0] is not None and entry[0] < cutoff):
        return None
    return entry[1], entry[2]


def _status_entry(payload: dict[str, Any] | None) -> _ChildFile | None:
    if payload is None or payload.get("version") != 1:
        return None
    host = payload.get("host_session_id")
    sessions = payload.get("sessions")
    if (host is not None and not isinstance(host, str)) or not isinstance(sessions, list):
        return None
    heartbeat = None
    text = payload.get("heartbeat_at")
    if text is not None:
        if not isinstance(text, str):
            return None
        try:
            heartbeat = datetime.datetime.fromisoformat(text)
        except ValueError:
            return None
        if heartbeat.tzinfo is None:
            return None
    return (
        heartbeat,
        host,
        [
            (item["session_id"], item["status"])
            for item in sessions
            if isinstance(item, dict) and isinstance(item.get("session_id"), str) and isinstance(item.get("status"), str)
        ],
    )
