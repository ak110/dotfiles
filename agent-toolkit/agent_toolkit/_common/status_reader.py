from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import re
from typing import Any, Literal

from agent_toolkit._common import session_layout
from agent_toolkit._common.process_identity import recorded_processes
lazy from agent_toolkit._common import (
    agents_generation_index,
    display_time,
    reclaim_records,
    service_alive,
    session_registry,
    state_paths,
)

HEARTBEAT_EXPIRY_SECONDS = 120
_ACTIVE_STATUSES = frozenset({"starting", "running"})
type EndStatus = Literal["completed", "failed", "interrupted"]


@dataclasses.dataclass
class SessionSnapshot:
    """読み取れたsessionと、完全な集計を妨げた取得失敗を保持する。"""

    sessions: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    failures: list[str] = dataclasses.field(default_factory=list)


def heartbeat_cutoff() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=HEARTBEAT_EXPIRY_SECONDS)


def heartbeat_is_current(payload: dict[str, Any], cutoff: datetime.datetime) -> bool:
    value = payload.get("heartbeat_at")
    if not isinstance(value, str):
        return True
    try:
        heartbeat = datetime.datetime.fromisoformat(value)
    except ValueError:
        return False
    return heartbeat.tzinfo is not None and heartbeat >= cutoff


def root_has_live_writer(
    root_session_id: str, state_root: pathlib.Path | None = None, *, cutoff: datetime.datetime | None = None
) -> bool:
    if cutoff is None:
        cutoff = heartbeat_cutoff()
    for path in session_layout.list_status_files(root_session_id, state_root):
        try:
            payload = read_payload(path)
        except OSError, UnicodeError, ValueError:
            return True
        if heartbeat_is_current(payload, cutoff):
            return True
    return False


def ownerless_root_session_ids(exclude: str | None, state_root: pathlib.Path | None = None) -> list[str]:
    cutoff = heartbeat_cutoff()
    return [
        root_session_id
        for root_session_id in session_layout.list_root_session_ids(state_root)
        if root_session_id != exclude and not root_has_live_writer(root_session_id, state_root, cutoff=cutoff)
    ]


def owner_processes_exited(
    session_id: str,
    resolution: session_registry.SessionResolution,
    state_root: pathlib.Path | None = None,
) -> bool:
    """投影の更新は所有の証拠にせず、記録した実行主体と他の実writerの両方を照合する。 pyfltr: allow-comment"""
    if (
        not resolution.inferred_terminal
        or resolution.interruption != session_registry.OWNER_PROCESSES_EXITED
        or resolution.resume_pending
    ):
        return False
    return no_live_writer(session_id, resolution, state_root)


def no_live_writer(
    session_id: str,
    resolution: session_registry.SessionResolution,
    state_root: pathlib.Path | None = None,
) -> bool:
    if resolution.state is not session_registry.Resolution.TERMINAL or resolution.resume_pending:
        return False
    if not resolution.inferred_terminal and (
        resolution.owner_process is None
        or any(
            process.exists() or reclaim_records.pending(process.pid, process.create_time)
            for process in (resolution.owner_process, *resolution.executor_processes)
        )
    ):
        return False
    cutoff = heartbeat_cutoff()
    state_root = state_paths.state_dir() if state_root is None else state_root
    try:
        owner = resolution.owner_process
        if owner is not None and service_alive.owner_held(state_root, owner.pid, owner.start_id):
            return False
        for root in session_layout.list_root_session_ids(state_root, strict=True):
            for path in session_layout.list_status_files(root, state_root, strict=True):
                try:
                    payload = read_payload(path)
                except FileNotFoundError:
                    continue
                if payload.get("aggregate_projection") is True or not heartbeat_is_current(payload, cutoff):
                    continue
                rows = payload.get("sessions")
                if not isinstance(rows, list) or not any(
                    isinstance(row, dict) and row.get("session_id") == session_id for row in rows
                ):
                    continue
                processes = recorded_processes({"processes": [payload.get("writer_process")]})
                if not processes:
                    return False
                writer = processes[0]
                # pyfltr: allow-comment 旧版の集約状態には目印が無い。世代索引で起動単位を確認し、直接writerと区別する。
                if writer.exists() and not agents_generation_index.registered_live_writer(state_root, writer.pid):
                    return False
    except OSError, UnicodeError, ValueError:
        return False
    return True


def registry_end_status(session_id: str, turn_seq: object, state_root: pathlib.Path | None = None) -> EndStatus | None:
    """登録簿が同じか後のturnの確定済み終端か解放を示すとき、その終了状態を返す。 pyfltr: allow-comment

    投影の稼働行は書込主体が消えると更新されずに残るため、行ごとに登録簿の記録と突き合わせる。
    再開予約中、終了の推定（記録プロセスの不在）、読めない・未登録の記録、前のturnの終端は終端と判定しない。
    稼働中の担当と正当な後続turnを稼働中のまま残すためである。
    """
    try:
        resolution = session_registry.resolve(session_id, state_root=state_root)
    except OSError, ValueError:
        return None
    if resolution.resume_pending:
        return None
    if resolution.state is session_registry.Resolution.TERMINAL and not resolution.inferred_terminal:
        info = resolution.resume_info
    elif resolution.state is session_registry.Resolution.RELEASED:
        info = resolution.resume_info or resolution.handoff_info
    else:
        return None
    recorded = resolution.recorded_turn_seq
    if recorded is None and info is not None:
        recorded = info.turn_seq
    row_turn = turn_seq if isinstance(turn_seq, int) and not isinstance(turn_seq, bool) else None
    if row_turn is None:
        # turnを持たない旧形式の行は、後続turnの公開で上書きされない解放だけで終端と判定する。 pyfltr: allow-comment
        if resolution.state is not session_registry.Resolution.RELEASED:
            return None
    elif recorded is not None and recorded < row_turn:
        return None
    if info is not None and info.status in ("completed", "failed", "interrupted"):
        return info.status
    return "interrupted"


def read_payload(path: pathlib.Path) -> dict[str, Any]:
    payload: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("status payload is not an object")
    return payload


def is_projection_candidate(path: pathlib.Path, writer: str) -> bool:
    base = re.escape(writer.removesuffix(".json"))
    return path.name == writer or re.fullmatch(rf"{base}-p[0-9]+\.json", path.name) is not None


def is_writer_projection(path: pathlib.Path, writer: str, payload: dict[str, Any]) -> bool:
    if path.name == writer:
        return True
    process = payload.get("writer_process")
    pid = process.get("pid") if isinstance(process, dict) else None
    return type(pid) is int and pid > 0 and path.name == f"{writer.removesuffix('.json')}-p{pid}.json"


def load_root(
    root_session_id: str,
    state_root: pathlib.Path | None = None,
    *,
    cutoff: datetime.datetime | None = None,
    reconcile_registry: bool = True,
    owner_status_file: str | None = None,
) -> SessionSnapshot:
    """同じrootの状態を更新時刻で重複排除し、欠損のある観測には取得失敗を添える。 pyfltr: allow-comment

    稼働中の行は`registry_end_status`で登録簿と突き合わせ、確定した終端・解放があればその状態へ置き換える。
    """
    snapshot = SessionSnapshot()
    if cutoff is None:
        cutoff = heartbeat_cutoff()
    try:
        paths = session_layout.list_status_files(root_session_id, state_root, strict=True)
    except OSError as exc:
        snapshot.failures.append(f"{root_session_id}: {type(exc).__name__}")
        return snapshot
    for path in paths:
        if owner_status_file is not None and not is_projection_candidate(path, owner_status_file):
            continue
        try:
            payload = read_payload(path)
        except (OSError, UnicodeError, ValueError) as exc:
            snapshot.failures.append(f"{root_session_id}/{path.name}: {type(exc).__name__}")
            continue
        if owner_status_file is not None and not is_writer_projection(path, owner_status_file, payload):
            continue
        if "heartbeat_at" in payload and not isinstance(payload["heartbeat_at"], str):
            # 一覧の旧形式との互換性は保ち、壊れた生存情報を完全な資源集計とは扱わない。
            snapshot.failures.append(f"{root_session_id}/{path.name}: invalid heartbeat_at")
        if not heartbeat_is_current(payload, cutoff):
            value = payload.get("heartbeat_at")
            try:
                heartbeat = datetime.datetime.fromisoformat(value) if isinstance(value, str) else None
            except ValueError:
                heartbeat = None
            if heartbeat is None or heartbeat.tzinfo is None:
                snapshot.failures.append(f"{root_session_id}/{path.name}: invalid heartbeat_at")
            continue
        raw_sessions = payload.get("sessions")
        if not isinstance(raw_sessions, list):
            snapshot.failures.append(f"{root_session_id}/{path.name}: invalid sessions")
            continue
        for raw in raw_sessions:
            session_id = raw.get("session_id") if isinstance(raw, dict) else None
            if not isinstance(raw, dict) or not isinstance(session_id, str):
                snapshot.failures.append(f"{root_session_id}/{path.name}: invalid session")
                continue
            host = payload.get("host_session_id")
            session: dict[str, Any] = dict(
                raw, owner_status_file=path.name, host_session_id=host if isinstance(host, str) else None
            )
            previous = snapshot.sessions.get(session_id)
            if previous is None or display_time.iso_sort_key(previous.get("updated_at")) <= display_time.iso_sort_key(
                session.get("updated_at")
            ):
                snapshot.sessions[session_id] = session
    if reconcile_registry:
        for session_id, session in snapshot.sessions.items():
            if session.get("status") in _ACTIVE_STATUSES and (
                end := registry_end_status(session_id, session.get("turn_seq"), state_root)
            ):
                # 行は残し、所有する状態ファイルと委譲元の識別を結果・通知の回収経路に保つ。 pyfltr: allow-comment
                session["status"] = end
                session["registry_superseded"] = True
    return snapshot
