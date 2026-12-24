"""同じrootの状態ファイルを読み、書込主体の生存と、稼働中の子孫を持つsessionを求める。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import pathlib
from typing import Any

from agent_toolkit._agents_server.shared_layout import (
    RESERVED_DIRECTORY_NAMES,
    list_root_session_ids,
    list_status_files,
    valid_session_id,
)
from agent_toolkit._common import display_time, status_reader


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


type _ChildFile = tuple[datetime.datetime | None, str | None, list[tuple[str, str]]]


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
    if text is not None and (heartbeat := display_time.parse_aware(text)) is None:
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
