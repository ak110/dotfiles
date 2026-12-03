"""巡回の開始時集合とローカルに取り込まれたWIを比べ、未通知の変化を届ける。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import subprocess
import time
import uuid
from typing import NamedTuple
lazy import json

lazy import filelock

from agent_toolkit._common import process_loop_session, session_state
lazy from agent_toolkit._atk.wi import (
    background_sync,
    process_loop_log,
    process_loop_schedule,
    queue_changes,
    snapshot,
    sync,
    uwi_scan,
    wait,
)
lazy from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
lazy from agent_toolkit._common import session_activity, uwi_watch
lazy from agent_toolkit._common.delegated_session import is_delegated
lazy from agent_toolkit._common.next_action import ActionableError
lazy from agent_toolkit._hooks import uwi_completion
lazy from agent_toolkit._hooks.notice import NoticeText, formatter
lazy from agent_toolkit._hooks.notice_render import process_loop_control, wi_queue_changes

_STATE_KEY = "process_wi_change_notifications"
_PULL_INTERVAL_SECONDS = 60.0
_ABORT_NOTICE_KEY = "process_loop_abort_notice"
_SCHEDULE_STAMP_KEY = "process_loop_schedule_stamp"
_control_notice = formatter("process-loop-control")
_SCAN_KEYS = ("notes", "index_path", "stamp", "pending_answers")
_SCOPE_KEYS = (session_state.PROCESS_WI_STATE_KEY, session_state.PROCESS_WI_STARTED_AT_KEY)


class QueueNotice(NamedTuple):
    text: NoticeText
    receipt: str


def clear(state: dict) -> None:
    state.pop(_STATE_KEY, None)
    snapshot.clear_direct_start(state)


def _schedule_pull(notes: pathlib.Path, session_id: str, current: dict, now: float) -> None:
    last_fetch = background_sync.read_status(notes).get("last_fetch")
    if isinstance(last_fetch, (int, float)) and now - last_fetch < _PULL_INTERVAL_SECONDS:
        return
    previous = current.get("pull_at")
    if isinstance(previous, (int, float)) and now - previous < _PULL_INTERVAL_SECONDS:
        return
    if not sync.has_remote(notes):
        return

    def reserve(state: dict) -> dict | None:
        observed = state.get(_STATE_KEY, {})
        last = observed.get("pull_at")
        if isinstance(last, (int, float)) and now - last < _PULL_INTERVAL_SECONDS:
            return None
        state[_STATE_KEY] = {**observed, "pull_at": now}
        return state

    if session_state.update_state(session_id, reserve):
        background_sync.schedule(notes)


def _route_answers(answers: dict[str, tuple[str, str]], result: dict[str, str], session_id: str) -> dict[str, tuple[str, str]]:
    pending: dict[str, tuple[str, str]] = {}
    active_submitters = None
    for key, answer in answers.items():
        submitter, line = answer
        filename = key.removeprefix(f"{WI_TYPE_UWI}:")
        sender = session_state.read_state(submitter)
        if uwi_completion.delivered(sender, filename):
            continue
        if filename in uwi_watch.awaiting(sender):
            if active_submitters is None and submitter != session_id:
                active_submitters = session_activity.living_root_session_ids()
            if submitter == session_id or submitter in (active_submitters or ()):
                pending[key] = answer
                continue
            # 生存判定の間に投入元が受領して終了した場合も、巡回へは重ねて通知しない。  # pyfltr: allow-comment
            if uwi_completion.delivered(session_state.read_state(submitter), filename):
                continue
        result[key] = line
    return pending


def build_control_notice(session_id: str) -> str | None:
    if (
        not process_loop_session.is_identified_process_loop_session(session_id, os.environ)
        or is_delegated(os.environ)
        or os.environ.get(process_loop_session.ONCE_ENV) == "1"
    ):
        return None
    abort = False
    instructions = schedule = None
    try:
        try:
            request = process_loop_log.abort_path().read_text(encoding="utf-8") or "legacy"
        except FileNotFoundError:
            request = None

        def remember(state: dict) -> dict | None:
            if state.get(_ABORT_NOTICE_KEY) == request:
                return None
            return {**state, _ABORT_NOTICE_KEY: request}

        if session_state.update_state(session_id, remember) and request is not None:
            abort = True
    except OSError, UnicodeError:
        pass
    try:
        if process_loop_log.has_instructions():
            with process_loop_log.launch_instructions(timeout=0) as fetched:
                pass
            instructions = fetched
    except OSError, UnicodeError, ValueError, filelock.Timeout:
        pass
    try:
        # 毎ツール呼び出しの経路のため、判定の状態ファイルが前回から変わった時だけ読む。  # pyfltr: allow-comment
        if process_loop_schedule.changed(session_state.read_state(session_id).get(_SCHEDULE_STAMP_KEY)) is not None:
            schedule = process_loop_schedule.take_signal(session_id, instructions=False, lock_timeout=0)
            stamp = process_loop_schedule.changed(None)
            session_state.update_state(session_id, lambda state: {**state, _SCHEDULE_STAMP_KEY: stamp})
    except OSError, UnicodeError, ValueError, filelock.Timeout:
        pass
    if not (abort or instructions or schedule):
        return None
    return _control_notice(
        process_loop_control(abort=abort, instructions=instructions, schedule=schedule), tag="notice", subject=uuid.uuid4().hex
    )


def build_notice(session_id: str) -> QueueNotice | None:
    state = session_state.read_state(session_id)
    if not state.get(session_state.PROCESS_WI_STATE_KEY) and not process_loop_session.is_identified_process_loop_session(
        session_id, os.environ
    ):
        return None
    current = state.get(_STATE_KEY, {})
    try:
        notes = uwi_scan.private_notes_root()
        if notes is None:
            return None
        location = current.get("index_path") if current.get("notes") == str(notes) else None
        index = pathlib.Path(location) if isinstance(location, str) else wait.index_path(notes)
        stamp = wait.index_stamp(index)
        _schedule_pull(notes, session_id, current, time.time())
        if stamp is None or (location is not None and stamp == current.get("stamp") and not current.get("pending_answers")):
            return None
        with sync.repo_lock(notes, timeout=0):
            live = session_state.read_state(session_id)
            scope = [state.get(key) for key in _SCOPE_KEYS]
            if any(live.get(key) != expected for key, expected in zip(_SCOPE_KEYS, scope, strict=True)):
                return None
            current = live.get(_STATE_KEY, {})
            same_index = current.get("notes") == str(notes) and stamp == current.get("stamp")
            if same_index:
                # 投入元の終了・受領はindexを変更しないため、前回保留した回答の宛先だけ判定し直す。  # pyfltr: allow-comment
                result: dict[str, str] = {}
                answers = current.get("pending_answers", {})
            else:
                sources = snapshot.progress_sources(session_id)
                if not sources or any(row.get("notes") != str(notes.resolve()) for row in sources.values()):
                    return None
                sync.ensure_mutation_allowed(notes)
                notified = set(current.get("notified", ()))
                if process_loop_session.is_identified_process_loop_session(session_id, os.environ):
                    # 起動コマンドの判定が統括へ届けた新着は、この通知で重ねて知らせない。  # pyfltr: allow-comment
                    notified |= process_loop_schedule.delivered_new_work(session_id)
                result, answers = queue_changes.scan(notes, sources, notified)
            pending = _route_answers(answers, result, session_id)
            if wait.index_stamp(index) != stamp:
                return None
            if same_index and not result and pending == answers:
                return None
            updates = {"notes": str(notes), "index_path": str(index), "stamp": stamp, "pending_answers": pending}
            before = {key: current.get(key) for key in _SCAN_KEYS}
            if not result:
                _remember(session_id, scope, before, updates, [])
                return None
            receipt = json.dumps(
                {
                    "before": before,
                    "scope": scope,
                    "updates": updates,
                    "ids": list(result),
                    "circuit": process_loop_session.is_identified_process_loop_session(session_id, os.environ),
                }
            )
    except ActionableError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, filelock.Timeout, SystemExit:
        # 走査に失敗したWIキューの状態は確定せず、次の操作か既存の30分点検で確認する。  # pyfltr: allow-comment
        return None

    return QueueNotice(wi_queue_changes(changes=list(result.values())), receipt)


def finish_notice(session_id: str, receipt: str) -> None:
    state = json.loads(receipt)
    identifiers = state["ids"]
    if not _remember(session_id, state["scope"], state["before"], state["updates"], identifiers):
        raise OSError("新着WIの送達を記録できない")
    if state["circuit"]:
        process_loop_schedule.mark_delivered(session_id, [f"new_work:{key}" for key in identifiers])


def _remember(session_id: str, scope: list, before: dict, updates: dict, identifiers: list[str]) -> bool:
    def remember(value: dict) -> dict | None:
        if any(value.get(key) != expected for key, expected in zip(_SCOPE_KEYS, scope, strict=True)):
            return None
        previous = value.get(_STATE_KEY, {})
        if previous.get("notes") not in (None, before["notes"], updates["notes"]):
            return None
        applicable = all(previous.get(key) == before[key] for key in _SCAN_KEYS)
        if not applicable and not identifiers:
            return None
        notified = set(previous.get("notified", ()))
        value[_STATE_KEY] = {
            **previous,
            **(updates if applicable else {}),
            "notified": sorted(notified.union(identifiers)),
        }
        return value

    return session_state.update_state(session_id, remember)
