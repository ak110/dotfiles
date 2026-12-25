from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import pathlib
import re
import subprocess
import uuid
from collections.abc import Collection, Generator, Mapping
from typing import Any

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import (
    agents_db,
    file_lock,
    registry_index,
    session_registry,
    state_paths,
    task_documents,
    work_holder,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.process_identity import recorded_processes
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import lane_run, worktree_usage

_OWNER_RECORD = re.compile(r"^所有登録[:：][ \t]*(?P<path>\S.*?)[ \t]*\r?$", re.MULTILINE)
_LANE_ROLE = re.compile(r"^担当種別[:：][ \t]*レーン担当[ \t]*\r?$", re.MULTILINE)
_WRITE_DOCUMENT = f"exec{task_documents.TASK_DOCUMENT_SUFFIX}"


class LaneWorkerConflict(ActionableError):
    pass


@dataclasses.dataclass(frozen=True)
class Lane:
    record_path: pathlib.Path
    record: Mapping[str, Any]


@dataclasses.dataclass(frozen=True)
class Launch:
    prompt: str
    cwd: str
    launch_kind: str
    launcher: str | None


def _lanes() -> list[Lane]:
    return [
        Lane(pathlib.Path(entry["record_path"]), entry["record"])
        for entry in lane_records.list_resources()["records"]
        if isinstance(entry["record"].get("worktree"), str) and not lane_records.recovered(entry["record"])
    ]


def _inside(cwd: str, worktree: str) -> bool:
    try:
        base = pathlib.Path(cwd).resolve()
    except OSError:
        return False
    return base.is_relative_to(pathlib.Path(worktree))


def _orchestrators() -> frozenset[str]:
    return orchestrator_identity.known_sessions(state_file.read(orchestrator_identity.supervisor_directory()))


def lane_of(launch: Launch, lanes: list[Lane] | None = None) -> Lane | None:
    if launch.launch_kind != "delegate":
        return None
    document = task_documents.launched_task_document(launch.prompt)
    if document is not None and (document.name != _WRITE_DOCUMENT or _LANE_ROLE.search(launch.prompt) is None):
        return None
    lanes = _lanes() if lanes is None else lanes
    named = _OWNER_RECORD.search(launch.prompt)
    lane = next((item for item in lanes if named is not None and str(item.record_path) == named["path"]), None) or next(
        (item for item in lanes if _inside(launch.cwd, item.record["worktree"])), None
    )
    if lane is None or document is None and launch.launcher not in _orchestrators():
        return None
    return lane


def _reservation(lane: Lane) -> pathlib.Path:
    name = hashlib.sha256(str(lane.record_path).encode()).hexdigest()[:32]
    return state_paths.state_dir() / "lane-workers" / f"{name}.json"


def _read(path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError, UnicodeError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


@contextlib.contextmanager
def _locked(path: pathlib.Path) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as stream:
        file_lock.acquire_lock(stream)
        try:
            yield
        finally:
            file_lock.release_lock(stream)


def _running_worker(lane: Lane, excluded: Collection[str]) -> str | None:
    lanes = _lanes()
    for identifier, entry in sorted(registry_index.all_entries().items()):
        if identifier in excluded or not entry.cwd or not (entry.pending or entry.claimed):
            continue
        resolution = session_registry.resolve(identifier)
        info = resolution.resume_info
        if resolution.phase not in session_registry.ACTIVE_PHASES or info is None:
            continue
        found = lane_of(Launch(info.launch_info.prompt, info.cwd, info.launch_kind, entry.launcher), lanes)
        if found is not None and found.record_path == lane.record_path:
            return identifier
    return None


def is_working(lane: Lane) -> bool | None:
    """判定できない時は`None`を返す。使う側は、担当がいないとは扱わない。 pyfltr: allow-comment(判断の理由)"""
    record = dict(lane.record)
    if any(process.exists() for process in recorded_processes(_read(_reservation(lane)))) or lane_run.is_running(
        lane.record_path, record
    ):
        return True
    phases = _owner_phases(record).values()
    if session_registry.ACTIVE_PHASES.intersection(phases):
        return True
    unknown = session_registry.Phase.UNREADABLE in phases
    try:
        if worktree_usage.running_sessions(pathlib.Path(record["worktree"])):
            return True
    except OSError, ValueError, subprocess.SubprocessError:
        unknown = True
    if _running_worker(lane, ()) is not None:
        return True
    return None if unknown else False


def _owner_phases(record: dict[str, Any]) -> dict[str, session_registry.Phase]:
    if not isinstance(record.get("wis"), list):
        return {}
    supervisor = state_file.supervisor_state()
    owners = lane_records.delegate_sessions(lane_records.allocation(record)["lane_wis"])
    return {session: work_holder.trace(session, supervisor).phase for session in owners}


def _conflict(lane: Lane, holder: str, action: str) -> LaneWorkerConflict:
    name = lane_records.display_lane(dict(lane.record))
    return LaneWorkerConflict(
        Check.OWNER.explain(
            f"{name}では別のレーン担当が{holder}。同じレーンの担当は1人に限るため、この要求では作業を始めていない"
        ),
        next_action=action,
    )


@contextlib.contextmanager
def reserve(lane: Lane, *, excluded: Collection[str] = (), lane_run_owner: bool = False) -> Generator[None]:
    path = _reservation(lane)
    token = uuid.uuid4().hex
    with _locked(path):
        held = _read(path)
        if any(process.exists() for process in recorded_processes(held)):
            raise _conflict(
                lane,
                "起動中か再開中",
                "先の起動の結果を待ち、`atk agents list`で担当のsession_idを確かめる。依頼し直す必要はない",
            )
        if (running := _running_worker(lane, excluded)) is not None:
            raise _conflict(
                lane,
                f"動作中（session_id={running}）",
                f"その担当の結果を`atk agents wait`で待つか、指示を`atk agents send-message`で{running}へ送る。"
                "交代する時は、その担当の終了を確かめてから起動する",
            )
        unreadable = [
            session
            for session, phase in _owner_phases(dict(lane.record)).items()
            if phase is session_registry.Phase.UNREADABLE and session not in agents_db.with_conversations(excluded)
        ]
        if unreadable:
            raise _conflict(
                lane,
                f"動いているか分からない（登録を読めないsession_id={'、'.join(unreadable)}）",
                "`atk agents show <session_id>`で読めない理由を確かめる。担当が動いていないと確かめたら、"
                "そのレーンのWIを`atk wi start-processing`で自分の担当にしてから起動する",
            )
        if not lane_run_owner and lane_run.is_running(lane.record_path, dict(lane.record)):
            raise _conflict(lane, "`lane-run`で動作中", "`lane-run`の終了を待ち、その報告を読んでから起動する")
        owner = session_registry.owner_process()
        if owner is None:
            raise RuntimeError("レーン担当の起動を所有するプロセスの識別を取得できない")
        atomic_write(path, json.dumps({"token": token, "processes": [session_registry.process_payload(owner)]}) + "\n")
    try:
        yield
    finally:
        with _locked(path):
            if _read(path).get("token") == token:
                path.unlink(missing_ok=True)
