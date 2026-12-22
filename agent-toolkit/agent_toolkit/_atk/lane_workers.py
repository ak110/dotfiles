"""同じレーンで作業するレーン担当を1人に限る予約と照合。  pyfltr: allow-comment

登録簿とrunnerのDBは始まった担当だけを載せるため、確認から登録までの間は、レーンごとのロックの下で書く予約が後発を止める。
予約したプロセスが消えた予約と、終了した担当は、後発を止めない。
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import pathlib
import re
import uuid
from collections.abc import Collection, Generator, Mapping
from typing import Any

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop import orchestrator_identity, state_file
from agent_toolkit._common import (
    file_lock,
    registry_index,
    session_registry,
    state_paths,
    task_documents,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.process_identity import recorded_processes
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import lane_run

_OWNER_RECORD = re.compile(r"^所有登録[:：][ \t]*(?P<path>\S.*?)[ \t]*\r?$", re.MULTILINE)
_LANE_ROLE = re.compile(r"^担当種別[:：][ \t]*レーン担当[ \t]*\r?$", re.MULTILINE)
_WRITE_DOCUMENT = f"exec{task_documents.TASK_DOCUMENT_SUFFIX}"


class LaneWorkerConflict(ActionableError):
    """同じレーンで別のレーン担当が動いているため、作業を始めずに断る。  pyfltr: allow-comment"""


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
    """レーン担当を起動しうる会話。CLIからの起動は、スーパーバイザーの会話IDで登録される。  pyfltr: allow-comment"""
    state = state_file.read(orchestrator_identity.supervisor_directory()) or {}
    rows = state.get("orchestrators")
    history = [row.get("session_id") for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    known = (orchestrator_identity.supervisor_of(state), state.get("orchestrator"), *history)
    return frozenset(value for value in known if isinstance(value, str) and value)


def lane_of(launch: Launch, lanes: list[Lane] | None = None) -> Lane | None:
    """レーン担当の起動なら、そのレーンを返す。  pyfltr: allow-comment

    役割文書の起動は`担当種別`がレーン担当の`exec`だけ、自由本文の委譲はオーケストレーターが起動したものだけを数える。
    レーン担当が自分の配下に起動する実装・レビュー・調査の担当は数えない。
    """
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


def is_working(lane: Lane) -> bool:
    """このレーンの担当が、起動中か動作中か、`lane-run`で動作中かを返す。  pyfltr: allow-comment"""
    return (
        any(process.exists() for process in recorded_processes(_read(_reservation(lane))))
        or _running_worker(lane, ()) is not None
        or lane_run.is_running(lane.record_path, dict(lane.record))
    )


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
    """登録簿へ載るまでの起動・再開を予約する。抜けた時に自分の予約だけを消す。  pyfltr: allow-comment

    `excluded`は、終了を確かめた交代元の担当か、起動・再開する担当自身とする。
    """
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
                f"その担当の結果を`atk agents wait`で待つか、指示を`send_message`で{running}へ送る。"
                "交代する時は、その担当の終了を確かめてから起動する",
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
