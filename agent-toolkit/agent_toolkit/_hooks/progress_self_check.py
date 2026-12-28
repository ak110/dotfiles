"""長い作業の途中で、繰り返し失敗している試験、放置された作業ツリー、未着手の回答を、主体ごとに30分間隔で調べ、対象を示して通知する。

機械注入のターン（タスク完了通知など）でも調べる。委譲先を待つ間に届くターンは主に機械注入で、除くと長い待機の間に点検の契機がなくなる。
見つからない時は何も届けない。
手順を読んで点検するよう頼む通知は、直後の行動を変えていなかった（2026年12月25日にやめた）。
通知の文を足す時も、対象の名前がないものは出さない。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import os
import pathlib
import time
import uuid

from agent_toolkit._agents_server.progress_findings import SELF_CHECK_INTERVAL_SECONDS
from agent_toolkit._common.delegated_session import is_delegated
from agent_toolkit._common.session_state import PROCESS_WI_STATE_KEY, read_state, update_state
from agent_toolkit._hooks import notice as _notice
from agent_toolkit._hooks.agent_id import is_main_agent_context, resolve_hook_agent_id
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._atk import lane_cleanup, lane_records
lazy from agent_toolkit._hooks import notice_render, notice_text, repeated_test_failures

STATE_KEY = "progress_self_check"
SOURCE = "progress-self-check"
_NOTICE_SCOPE = "progress_self_check"
_RESERVATION_SECONDS = 120
_WAIT_RETURN_TOLERANCE_SECONDS = 60
_ORPHAN_KEEP_NOTICE_SECONDS = 24 * 60 * 60

_llm_notice = _notice_formatter(SOURCE)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def answered_wi_notice(session_id: str) -> str:
    from agent_toolkit._atk.wi.listing import progress_new_wis

    if not read_state(session_id).get(PROCESS_WI_STATE_KEY):
        return ""
    try:
        rows = progress_new_wis(session_id)
    except (Exception, SystemExit) as error:  # noqa: BLE001  # 確認できない旨を本文に示して返す
        return notice_render.answered_uwis_unknown(error=type(error).__name__)
    answered = [row.filename for row in rows or () if row.answered_inbox]
    return notice_render.answered_uwis(names=answered) if answered else ""


def _orphan_worktree_notice(cwd: object, now: float) -> str:
    if not isinstance(cwd, str) or not pathlib.Path(cwd).is_absolute():
        return ""
    caller = pathlib.Path(cwd)
    try:
        repo = lane_cleanup.repository_at(caller)
        if repo is None:
            return ""
        resources = lane_records.list_resources()
        if resources["errors"]:
            raise ValueError(resources["errors"][0]["reason"])
        rows = lane_cleanup.classify_orphans(repo, resources["records"], caller=caller, now=now)
    except lane_records.record_errors() as error:
        return notice_render.orphan_worktrees_unknown(error=f"{type(error).__name__}: {error}")
    trees = [row for row in rows if row["worktree"] and not caller.is_relative_to(row["worktree"])]
    removable = [row["worktree"] for row in trees if row["removable"] and row["origin"] == "agent"]
    retained = [
        row["worktree"]
        for row in trees
        if row["worktree"] not in removable
        and row["age_seconds"] is not None
        and row["age_seconds"] > _ORPHAN_KEEP_NOTICE_SECONDS
    ]
    return notice_render.orphan_worktrees(removable=removable, retained=retained) if removable or retained else ""


def claim_notice(payload: dict, *, now: float | None = None, wait_return: bool = False) -> str | None:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    agent_id = resolve_hook_agent_id(payload)
    current_time = time.time() if now is None else now
    since: float | None = None
    reservation = ""

    def update(state: dict) -> dict | None:
        nonlocal since, reservation
        entries = state.get(STATE_KEY)
        entries = dict(entries) if isinstance(entries, dict) else {}
        entry = entries.get(agent_id)
        entry = dict(entry) if isinstance(entry, dict) else {}
        started_at = _number(entry.get("started_at"))
        if started_at is None:
            entries[agent_id] = {"started_at": current_time, "last_notified_at": current_time}
            state[STATE_KEY] = entries
            return state
        previous = _number(entry.get("last_notified_at"))
        previous = started_at if previous is None else previous
        if current_time - previous < (SELF_CHECK_INTERVAL_SECONDS - (_WAIT_RETURN_TOLERANCE_SECONDS if wait_return else 0)):
            return None
        held_at = _number(entry.get("reserved_at"))
        if held_at is not None and held_at <= current_time < held_at + _RESERVATION_SECONDS:
            return None
        since = previous
        reservation = uuid.uuid4().hex
        entries[agent_id] = {**entry, "reservation": reservation, "reserved_at": current_time}
        state[STATE_KEY] = entries
        return state

    if not update_state(session_id, update) or since is None:
        return None
    try:
        text = _render_notice(payload, session_id, agent_id, current_time, since)
    except Exception:
        finish_notice(session_id, agent_id, reservation, checked=False)
        raise
    if not text:
        finish_notice(session_id, agent_id, reservation, checked=True)
        return None
    _notice.stage_delivery(text, session_id, STATE_KEY, agent_id, reservation, effect="progress")
    return text


def reset_notice(session_id: str, agent_id: str) -> None:
    prefix = f"{_NOTICE_SCOPE}|{agent_id}|"

    def forget(state: dict) -> dict | None:
        notices = state.get("notice_fingerprints")
        if not isinstance(notices, dict):
            return None
        kept = {name: value for name, value in notices.items() if not name.startswith(prefix)}
        if len(kept) == len(notices):
            return None
        state["notice_fingerprints"] = kept
        return state

    update_state(session_id, forget)


def finish_notice(session_id: str, agent_id: str, reservation: str, *, checked: bool) -> None:
    matched = False

    def update(state: dict) -> dict | None:
        nonlocal matched
        entries = state.get(STATE_KEY)
        entry = entries.get(agent_id) if isinstance(entries, dict) else None
        if not isinstance(entry, dict) or entry.get("reservation") != reservation:
            return None
        matched = True
        reserved_at = entry.pop("reserved_at", None)
        entry.pop("reservation", None)
        if reserved_at is not None and checked:
            entry["last_notified_at"] = reserved_at
        return state

    if not update_state(session_id, update) and matched and checked:
        raise OSError("進捗点検の時刻を記録できない")


def _render_notice(payload: dict, session_id: str, agent_id: str, current_time: float, since: float) -> str:
    parent_notice = is_main_agent_context(payload) and not is_delegated(os.environ)
    failures = repeated_test_failures.repeated_failures(payload, since)
    answered = answered_wi_notice(session_id) if parent_notice else ""
    orphans = _orphan_worktree_notice(payload.get("cwd"), current_time) if parent_notice else ""
    due = str(current_time)
    notices = []
    with _notice.notice_cycle(session_id, _NOTICE_SCOPE, agent_id):
        if failures:
            body = notice_render.repeated_test_failures(failures=failures)
            fix = notice_text.REPEATED_TEST_FAILURES_FIX
            notices.append(_llm_notice(body, tag="warn", fix=fix, subject="tests", repeat_identity=due))
        if answered:
            fix = notice_text.ANSWERED_UWIS_FIX
            notices.append(_llm_notice(answered, tag="warn", fix=fix, subject="uwis", repeat_identity=due))
        if orphans:
            # 同じ作業ツリーは、一覧が変わるか会話が圧縮されるまで届け直さない。 pyfltr: allow-comment(判断の理由)
            fix = notice_text.ORPHAN_WORKTREES_FIX
            notices.append(_llm_notice(orphans, tag="warn", fix=fix, subject="worktrees", repeat_identity=orphans))
    return "\n".join(text for text in notices if text)
