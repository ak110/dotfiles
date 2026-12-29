from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import uuid
from collections.abc import Callable, Collection, Generator, Mapping
from typing import Any

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import (
    agents_db,
    connection_limit,
    delivery_class,
    diagnostic_redaction,
    file_lock,
    registry_index,
    session_registry,
    state_paths,
    task_documents,
    work_holder,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.process_identity import recorded_processes
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import worktree_usage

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
    return next((identifier for identifier, _ in _workers(lane, excluded, _lanes())), None)


def _workers(lane: Lane, excluded: Collection[str], lanes: list[Lane]) -> Generator[tuple[str, Launch]]:
    for identifier, entry in sorted(registry_index.all_entries().items()):
        if identifier in excluded or not entry.cwd or not (entry.pending or entry.claimed):
            continue
        resolution = session_registry.resolve(identifier)
        info = resolution.resume_info
        if resolution.phase not in session_registry.ACTIVE_PHASES or info is None:
            continue
        launch = Launch(info.launch_info.prompt, info.cwd, info.launch_kind, entry.launcher)
        found = lane_of(launch, lanes)
        if found is not None and found.record_path == lane.record_path:
            yield identifier, launch


_CHECK_WORKER = (
    "`atk agents list`で候補を探し、`atk agents show <session_id>`のpromptでレーン担当の所有登録と"
    "record_pathを照合する。一致する稼働中の担当が1人なら`atk agents send-message`でstarted_wisを伝える。"
    "判定できなければ送信と起動を保留する。担当の不在を確認した場合だけ、"
)
_FOLLOW = _CHECK_WORKER + "所有登録にrecord_pathを渡してレーン担当を起動する"


def notify_started(result: dict[str, Any], session_id: str | None, send: Callable[..., dict[str, Any]]) -> dict[str, str]:
    path = pathlib.Path(result["record_path"])
    unknown = {"status": "判定不能", "reason": "担当がいるか判定できない", "next_action": _FOLLOW}
    try:
        current = _read(path)
        if (
            current.get("worktree") != result["worktree"]
            or current.get("lane_started_at") != result.get("lane_started_at")
            or not set(result["started_wis"]) <= lane_records.held_wis(current)
        ):
            return unknown
        lane = Lane(path, current)
        workers = list(_workers(lane, (), [lane]))
        if not workers and _activity(lane) is False:
            return {"status": "届かなかった", "reason": "担当なし", "next_action": _FOLLOW}
        if len(workers) != 1:
            return unknown
        identifier, launch = workers[0]
        named = _OWNER_RECORD.search(launch.prompt)
        if not named or named["path"] != str(path) or not _inside(launch.cwd, result["worktree"]):
            return unknown
        target = agents_db.seat(identifier)
        caller = os.getenv(agents_db.AGENT_ENV) or lane_records.current_session_id()
        if not target:
            return unknown
        if any(name and agents_db.seat(name) == target for name in (caller, session_id)):
            return {"status": "届かなかった", "reason": "担当が実行者と同じ", "next_action": "started_wisを自分で進める"}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        return {
            "status": "判定不能",
            "reason": f"担当の照合に失敗: {diagnostic_redaction.exception_excerpt(error)}",
            "next_action": f"割当と着手は有効。{for_error(error, known=_FOLLOW)}",
        }

    return _deliver(target, result["started_wis"], send)


def _deliver(target: str, started: list[str], send: Callable[..., dict[str, Any]]) -> dict[str, str]:
    delivery_id = f"lane-{uuid.uuid4().hex}"
    check = f"`atk agents show {target} --delivery-id {delivery_id}`で受領を確かめ、未配送と分かるまで送り直さない"
    unconfirmed = {"status": "判定不能", "session_id": target, "next_action": check}
    prompt = f"このレーンで今回着手したWI: {'、'.join(started)}。所有登録を確かめ、atk wi start-processingで引き継ぐ。"
    try:
        reply = send(session_id=target, prompt=prompt, delivery_id=delivery_id, timeout=20)
    except (asyncio.CancelledError, OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        if delivery_class.classify(error) == delivery_class.UNDETERMINED:
            return {
                "status": "判定不能",
                "session_id": target,
                "reason": f"到達未確認: {diagnostic_redaction.exception_excerpt(error) or type(error).__name__}",
                "next_action": f"割当と着手は有効。{check}。{for_error(error, known='照会結果に従う')}",
            }
        return {
            "status": "届かなかった",
            "session_id": target,
            "reason": diagnostic_redaction.exception_excerpt(error),
            "next_action": f"割当と着手は有効。{for_error(error, known='通知の失敗原因を解消する')}。{_FOLLOW}",
        }
    delivery = reply.get("delivery")
    if delivery in {"steered", "reply_started"}:
        return {"status": "届いた", "session_id": target, "next_action": "追加の事実は再送せず、必要な事情だけを別に伝える"}
    if delivery in {"reply_failed", "reply_handoff_required"}:
        action = reply["next_action"]
        if delivery == "reply_handoff_required":
            reason = "前任には未配送。後任への引き継ぎが必要"
            action = f"{_CHECK_WORKER}次の手順で後任を起動する。「元の入力」は所有登録（record_path）とstarted_wis。{action}"
        else:
            reason = "担当の次のターンを開始できなかった"
            action = f"{action}。原因の解消後、{_FOLLOW}"
        return {
            "status": "届かなかった",
            "session_id": target,
            "reason": reason,
            "next_action": f"割当と着手は有効。{action}",
        }
    saved = delivery in {"queued", "reply_queued"}
    return {**unconfirmed, "reason": "保存済み・到達未確認" if saved else "到達未確認"}


def is_working(lane: Lane) -> bool | None:
    """判定できない時は`None`を返す。使う側は、担当がいないとは扱わない。 pyfltr: allow-comment(判断の理由)"""
    activity = _activity(lane)
    return True if activity or _running_worker(lane, ()) is not None else activity


def _activity(lane: Lane) -> bool | None:
    record = dict(lane.record)
    if any(process.exists() for process in recorded_processes(_read(_reservation(lane)))):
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


def _require_lane_engine(lane: Lane) -> None:
    """余り枠を別の製品へ替えたレーンで、元の製品の担当を再開させない。 pyfltr: allow-comment(判断の理由)"""
    engine = _read(lane.record_path).get("subscription_only")
    limit = connection_limit.current()
    if engine is not None and limit is not None and limit.engine != engine:
        raise LaneWorkerConflict(
            Check.OWNER.explain(
                f"{lane_records.display_lane(dict(lane.record))}は{engine}の余り枠で進めるレーンに替わったため、"
                f"{limit.engine}の担当は始められない"
            ),
            next_action="前任から引き継がずに、`atk agents start --role exec`で所有登録を渡して新しいレーン担当を起動する",
        )


@contextlib.contextmanager
def reserve(lane: Lane, *, excluded: Collection[str] = (), moving: bool = False) -> Generator[None]:
    path = _reservation(lane)
    token = uuid.uuid4().hex
    with _locked(path):
        if not moving:
            _require_lane_engine(lane)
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


@contextlib.contextmanager
def vacate(lane: Lane) -> Generator[None]:
    """枠待ちの子も自動で再開し、新しい担当と同じ作業ツリーへ書くため、残る会話が1つもない時だけ通す。
    pyfltr: allow-comment(判断の理由)
    """
    with reserve(lane, moving=True):
        if running := worktree_usage.running_sessions(pathlib.Path(lane.record["worktree"])):
            names = "、".join(item.session_id for item in running)
            raise _conflict(
                lane,
                f"残した会話が動作中か枠待ち（session_id={names}）",
                "その会話の結果を`atk agents wait`で待つか、`atk agents kill`で止めてから、同じ指定で再実行する",
            )
        yield
