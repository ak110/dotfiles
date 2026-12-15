"""巡回の開始時集合とローカルに取り込まれたWIを比べ、未通知の変化を届ける。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import subprocess
import time
from typing import NamedTuple
lazy import json

lazy import filelock

from agent_toolkit._common import output_policy, session_state
lazy from agent_toolkit._atk.wi import (
    background_sync,
    queue_changes,
    snapshot,
    sync,
    uwi_scan,
    wait,
)
lazy from agent_toolkit._atk.wi import uwi_answers as _uwi_answers
lazy from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
lazy from agent_toolkit._common import session_activity, uwi_watch
lazy from agent_toolkit._common.next_action import ActionableError
lazy from agent_toolkit._hooks.notice import NoticeText
lazy from agent_toolkit._hooks.notice_render import wi_queue_changes

_STATE_KEY = "process_wi_change_notifications"
GUIDANCE_SUBJECT = "main"
GUIDANCE_NAME = "wi_queue"
_PULL_INTERVAL_SECONDS = 60.0
_SCAN_KEYS = ("notes", "index_path", "stamp", "pending_answers")
_SCOPE_KEYS = (session_state.PROCESS_WI_STATE_KEY, session_state.PROCESS_WI_STARTED_AT_KEY)


class QueueNotice(NamedTuple):
    text: NoticeText
    receipt: str
    full_guidance: bool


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


def _route_answers(
    answers: dict[str, tuple[str, list[str]]], result: dict[str, list[str]], session_id: str
) -> dict[str, tuple[str, list[str]]]:
    pending: dict[str, tuple[str, list[str]]] = {}
    active_submitters = None
    for key, answer in answers.items():
        submitter, line = answer
        token = key.removeprefix(f"{WI_TYPE_UWI}:")
        filename = token.partition("#")[0]
        sender = session_state.read_state(submitter)
        if _uwi_answers.delivered(sender, token):
            continue
        if filename in uwi_watch.awaiting(sender):
            if active_submitters is None and submitter != session_id:
                active_submitters = session_activity.living_root_session_ids()
            if submitter == session_id or submitter in (active_submitters or ()):
                pending[key] = answer
                continue
            # 生存判定の間に投入元が受領して終了した場合も、巡回へは重ねて通知しない。  # pyfltr: allow-comment
            if _uwi_answers.delivered(session_state.read_state(submitter), token):
                continue
        result[key] = line
    return pending


def build_notice(session_id: str) -> QueueNotice | None:
    state = session_state.read_state(session_id)
    if not state.get(session_state.PROCESS_WI_STATE_KEY):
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
                result: dict[str, list[str]] = {}
                answers = current.get("pending_answers", {})
            else:
                sources = snapshot.progress_sources(session_id)
                if not sources or any(row.get("notes") != str(notes.resolve()) for row in sources.values()):
                    return None
                sync.ensure_mutation_allowed(notes)
                notified = set(current.get("notified", ()))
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
            guidance, full_guidance = output_policy.guidance_text(live, GUIDANCE_SUBJECT, GUIDANCE_NAME)
            receipt = json.dumps(
                {
                    "before": before,
                    "scope": scope,
                    "updates": updates,
                    "ids": list(result),
                }
            )
    except ActionableError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, filelock.Timeout, SystemExit:
        # 走査に失敗したWIキューの状態は確定せず、次の操作か既存の30分点検で確認する。  # pyfltr: allow-comment
        return None

    return QueueNotice(wi_queue_changes(changes=list(result.values()), guidance=guidance), receipt, full_guidance)


def finish_notice(session_id: str, receipt: str) -> None:
    state = json.loads(receipt)
    identifiers = state["ids"]
    if not _remember(session_id, state["scope"], state["before"], state["updates"], identifiers):
        raise OSError("新着WIの送達を記録できない")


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
