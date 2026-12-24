from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import os
import pathlib
from collections.abc import Callable, Generator
from typing import Any, Literal

from agent_toolkit._common import file_lock, private_directory
from agent_toolkit._common import session_launchers as _session_launchers
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.process_identity import ProcessIdentity, ProcessPayload, recorded_processes
from agent_toolkit._common.session_registry_records import (
    OWNER_PROCESSES_EXITED,
    OWNER_SERVER_STOPPED,
    SESSION_ID_PATTERN,
    ConnectionLabel,
    InterruptedTurn,
    InterruptionReason,
    LaunchInfo,
    ReleaseReason,
    ResumeInfo,
    SessionResolution,
    connection_label,
    interrupted_turns_payload,
    interruption_error,
    parse_resume_info,
    payload_server_instances,
    recorded_interrupted_turns,
    recorded_server_instance,
    recorded_turn,
    resolve_payload,
    running_ownership,
    validate_session_id,
    with_interrupted_turn,
)
from agent_toolkit._common.session_registry_state import (
    ACTIVE_PHASES,
    END_PHASES,
    RELEASED_IDENTITY_KEY,
    RELEASED_PHASES,
    RELEASED_RESUME_KEYS,
    Phase,
    Resolution,
    RunningOwnership,
    released_identity,
    released_source,
)
lazy from agent_toolkit._common import agents_db

__all__ = [
    "ACTIVE_PHASES",
    "ConnectionLabel",
    "END_PHASES",
    "LaunchInfo",
    "ReleaseReason",
    "InterruptionReason",
    "OWNER_PROCESSES_EXITED",
    "OWNER_SERVER_STOPPED",
    "RELEASED_PHASES",
    "ResumeInfo",
    "RunningOwnership",
    "connection_label",
    "interruption_error",
    "payload_server_instances",
    "running_ownership",
]

LAUNCHER_KEY = _session_launchers.LAUNCHER_KEY
HANDOFF_SUCCESSOR_KEY = "handoff_successor"
HandoffClaim = Literal["claimed", "started", "busy", "unregistered"]


_OWNER_PROCESS: ProcessIdentity | None = None


def owner_process() -> ProcessIdentity | None:
    global _OWNER_PROCESS
    if _OWNER_PROCESS is None or _OWNER_PROCESS.pid != os.getpid():
        _OWNER_PROCESS = ProcessIdentity.of(os.getpid())
    return _OWNER_PROCESS


def process_payload(process: ProcessIdentity) -> ProcessPayload:
    return process.payload()


def registry_directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return _session_launchers.registry_directory(_state_paths.state_dir() if state_root is None else state_root)


@contextlib.contextmanager
def registry_lock(session_id: str, *, state_root: pathlib.Path | None = None) -> Generator[None]:
    """公開・比較更新・掃引をsession単位で直列化する。登録簿のない7日超の実体だけ掃引が消す。  pyfltr: allow-comment"""
    validate_session_id(session_id)
    directory = registry_directory(state_root) / ".locks"
    directory.mkdir(mode=private_directory.MODE, parents=True, exist_ok=True)
    with (directory / f"{session_id}.lock").open("a+", encoding="utf-8") as handle:
        file_lock.acquire_lock(handle)
        try:
            yield
        finally:
            file_lock.release_lock(handle)


def resolve(
    session_id: str,
    *,
    state_root: pathlib.Path | None = None,
    load_payload: Callable[[pathlib.Path], object] | None = None,
    include_recorded_at: bool = False,
) -> SessionResolution:
    """再起動をまたぐsessionの状態を登録簿だけから解決する。  pyfltr: allow-comment

    statusline向けの状態ファイルは書き込み主体を特定できる処理でしか作られないため、入力にしない。
    終了の記録がない`running`は別プロセスが実行中の可能性を否定できないため、記録した全プロセスの消失を確かめた時だけ中断と解決し、
    プロセスの識別を持たない旧記録は実行中とする。
    `MISSING`・`RELEASED`は所有側の解放のほか7日の掃引でも生じ、終了結果の有無とは独立するため、呼び出し側は結果の有無を結果ファイルで判定する。
    """
    validate_session_id(session_id)
    if agents_db.is_agent_id(session_id):
        return _resolve_runner_agent(session_id, state_root)
    path = registry_directory(state_root) / f"{session_id}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8")) if load_payload is None else load_payload(path)
    except FileNotFoundError:
        return SessionResolution(Resolution.MISSING)
    except OSError, UnicodeError, json.JSONDecodeError:
        return SessionResolution(Resolution.UNREADABLE)
    resolution = resolve_payload(session_id, payload)
    if include_recorded_at and isinstance(payload, dict) and isinstance(updated_at := payload.get("updated_at"), str):
        return dataclasses.replace(resolution, recorded_at=updated_at)
    return resolution


def resolve_conversation(
    session_id: str, *, state_root: pathlib.Path | None = None, include_recorded_at: bool = False
) -> SessionResolution:
    """会話のIDから、どちらの側の担当の状態も解決する。会話を再開する処理では使わない。  pyfltr: allow-comment

    runnerの担当は会話のIDでは登録簿に現れない。`resolve`で解決すると、管理サービスが同じ会話を別に再開できてしまう。
    取り込んだ会話の登録には、管理サービスが手放した時の「停止」が残るため、登録より担当の状態を優先する。
    手放してから担当か後任が決まるまでは、起動を予約したプロセスが生きている間、手放す前と同じ「終了」とする。
    """
    payload: object = None

    def load(path: pathlib.Path) -> object:
        nonlocal payload
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload

    # 登録を先に読む。担当を足してから登録に後任を書くため、逆の順では取り込みの途中を見落とす。  # pyfltr: allow-comment
    resolution = resolve(session_id, state_root=state_root, load_payload=load, include_recorded_at=include_recorded_at)
    if (agent_id := agents_db.seat(session_id, state_root)) is not None:
        return _resolve_runner_agent(agent_id, state_root)
    if resolution.phase is Phase.STOPPED and isinstance(payload, dict) and _handoff_pending(payload):
        return dataclasses.replace(resolution, state=Resolution.TERMINAL, released_reason=None, released_at=None)
    return resolution


_RUNNER_RESOLUTIONS = {
    Phase.STOPPED: Resolution.RELEASED,
    Phase.RUNNING: Resolution.RUNNING,
    Phase.ENDED: Resolution.TERMINAL,
}


def _resolve_runner_agent(agent_id: str, state_root: pathlib.Path | None) -> SessionResolution:
    """runnerで動く担当は登録簿に書かれないため、同じ形の解決結果をDBの状態から返す。  pyfltr: allow-comment"""
    if not agents_db.exists(state_root):
        return SessionResolution(Resolution.MISSING)
    with agents_db.connect(state_root) as connection, agents_db.snapshot(connection):
        selected = agents_db.agent(connection, agent_id)
        if selected is None:
            return SessionResolution(Resolution.MISSING)
        row = agents_db.public_row(connection, selected)
        state = _RUNNER_RESOLUTIONS[agents_db.phase(connection, selected)]
    return SessionResolution(
        state,
        parse_resume_info(row),
        released_reason="stopped" if state is Resolution.RELEASED else None,
        released_at=selected["updated_at"] if state is Resolution.RELEASED else None,
        recorded_turn_seq=row["turn_seq"],
        owner_root_session_id=selected["owner_root"],
        recorded_at=selected["updated_at"],
    )


def close_orphaned(
    session_id: str, *, expected_owner: tuple[str | None, int | None], state_root: pathlib.Path | None = None
) -> bool:
    """持ち主の管理サービスが消えた担当の登録を、保持期限で手放した形に閉じる。  pyfltr: allow-comment

    `expected_owner`は呼び出し側が見た持ち主とturnで、変わっていれば閉じない。生きている書き手がいる時も閉じない。
    """
    from agent_toolkit._common import status_reader

    with registry_lock(session_id, state_root=state_root):
        path = registry_directory(state_root) / f"{session_id}.json"
        prior = _read_payload(path)
        resolution = resolve_payload(session_id, prior)
        instance = recorded_server_instance(prior)
        if (
            resolution.phase is Phase.RESUMING
            or expected_owner != (instance, recorded_turn(prior))
            or not status_reader.no_live_writer(session_id, resolution, state_root)
        ):
            return False
        payload: dict[str, Any] = {
            "version": 3,
            "session_id": session_id,
            "released_reason": "retention_expired",
            "turn_seq": recorded_turn(prior),
            "updated_at": datetime.datetime.now(datetime.UTC).isoformat(),
        }
        turns = recorded_interrupted_turns(prior)
        if resolution.phase is Phase.INFERRED_END:
            prior = dict(prior, status="interrupted", terminal=True, interruption=OWNER_PROCESSES_EXITED)
            if resolution.recorded_turn_seq is not None:
                lost = InterruptedTurn(resolution.recorded_turn_seq, OWNER_PROCESSES_EXITED, instance, payload["updated_at"])
                turns = with_interrupted_turn(turns, lost)
        info = resolution.resume_info or resolution.handoff_info
        if info is not None and info.launch_info.prompt:
            payload["handoff_info"] = released_source(prior)
        if resolution.resume_info is not None:
            key = RELEASED_RESUME_KEYS.get(resolution.resume_info.engine, "resume_info")
            payload[key] = prior.get(key, prior)
        if instance is not None:
            payload["server_instance"] = instance
        if (identity := released_identity(prior)) is not None:
            payload[RELEASED_IDENTITY_KEY] = identity
        if turns:
            payload["interrupted_turns"] = interrupted_turns_payload(turns)
        for key in (LAUNCHER_KEY, HANDOFF_SUCCESSOR_KEY):
            if key in prior:
                payload[key] = prior[key]
        atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n")
        return True


def handoff_successor(session_id: str, *, state_root: pathlib.Path | None = None) -> str | None:
    """前任の登録から、起動を確定した後任のIDを返す。予約中・未記録・読めない登録は後任なしとする。  pyfltr: allow-comment"""
    validate_session_id(session_id)
    return _started_successor(_read_payload(registry_directory(state_root) / f"{session_id}.json"))


def claim_handoff(predecessor: str, *, state_root: pathlib.Path | None = None) -> tuple[HandoffClaim, str | None]:
    """同じ前任の後任起動を1件に限る予約を取る。  pyfltr: allow-comment

    確定済みなら`("started", 後任ID)`、別のプロセスが予約中なら`("busy", None)`を返す。
    登録のない前任は記録先がないため`("unregistered", None)`を返し、予約しない。
    予約は起動中に登録ロックを保持せずに直列化するためのもので、予約したプロセスが消失すれば次の要求が取り直せる。
    runnerへの取り込みも、管理サービスに会話を手放させる前に同じ予約を取り、途中の「停止」を担当の終わりと取り違えさせない。
    予約と確定は前任の登録に置き、公開・解放で登録を置き換えても引き継ぐため、管理サービスの名前空間をまたいで同じ判定になる。
    2026-11-29、交代の確定を会話のメモリーだけで判定していたため、同じ前任から後任が2件起動した。
    """
    validate_session_id(predecessor)
    with registry_lock(predecessor, state_root=state_root):
        path = registry_directory(state_root) / f"{predecessor}.json"
        payload = _read_payload(path)
        if not payload:
            return "unregistered", None
        if (successor := _started_successor(payload)) is not None:
            return "started", successor
        # runnerの担当に取り込んだ会話の後任を、こちらで別に起動しない。  # pyfltr: allow-comment
        if _handoff_pending(payload) or agents_db.seat(predecessor, state_root) is not None:
            return "busy", None
        process = owner_process()
        payload[HANDOFF_SUCCESSOR_KEY] = {
            "state": "pending",
            "processes": [process_payload(process)] if process is not None else [],
            "updated_at": datetime.datetime.now(datetime.UTC).isoformat(),
        }
        atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n", fsync=True)
        return "claimed", None


def finish_handoff(predecessor: str, successor: str | None, *, state_root: pathlib.Path | None = None) -> str | None:
    """予約の結果を前任の登録へ記録し、確定した後任のIDを返す。  pyfltr: allow-comment

    `successor`が`None`なら、後任を起動しなかった失敗として予約を外し、次の要求に起動を許す。
    先に確定した後任があればそれを保ち、そのIDを返す。
    """
    validate_session_id(predecessor)
    if successor is not None:
        validate_session_id(successor)
    with registry_lock(predecessor, state_root=state_root):
        path = registry_directory(state_root) / f"{predecessor}.json"
        payload = _read_payload(path)
        if not payload:
            return successor
        if (existing := _started_successor(payload)) is not None:
            return existing
        if successor is None:
            if payload.pop(HANDOFF_SUCCESSOR_KEY, None) is not None:
                atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n", fsync=True)
            return None
        _write_successor(path, payload, successor)
        return successor


def mark_adopted(session_id: str, agent_id: str, *, state_root: pathlib.Path | None = None) -> None:
    """runnerの担当に取り込んだ会話へ、担当を後任として残す。登録のロックの中で呼ぶ。  pyfltr: allow-comment

    取り込みを知らない版の管理サービスは、担当のDBを見ないが、後任のある会話への追送と交代は断る。
    """
    path = registry_directory(state_root) / f"{session_id}.json"
    if payload := _read_payload(path):
        _write_successor(path, payload, agent_id)


def _write_successor(path: pathlib.Path, payload: dict[str, Any], successor: str) -> None:
    payload[HANDOFF_SUCCESSOR_KEY] = {
        "state": "started",
        "session_id": successor,
        "updated_at": datetime.datetime.now(datetime.UTC).isoformat(),
    }
    atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n", fsync=True)


def handed_off(session_id: str, *, state_root: pathlib.Path | None = None) -> bool:
    """後任を確定したか、生きているプロセスが後任の起動を予約しているかを返す。  pyfltr: allow-comment"""
    validate_session_id(session_id)
    payload = _read_payload(registry_directory(state_root) / f"{session_id}.json")
    return _started_successor(payload) is not None or _handoff_pending(payload)


def _handoff_pending(payload: dict[str, Any]) -> bool:
    entry = payload.get(HANDOFF_SUCCESSOR_KEY)
    return isinstance(entry, dict) and any(process.exists() for process in recorded_processes(entry))


def _started_successor(payload: dict[str, Any]) -> str | None:
    entry = payload.get(HANDOFF_SUCCESSOR_KEY)
    if not isinstance(entry, dict) or entry.get("state") != "started":
        return None
    successor = entry.get("session_id")
    return successor if isinstance(successor, str) and SESSION_ID_PATTERN.fullmatch(successor) else None


def _read_payload(path: pathlib.Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}
