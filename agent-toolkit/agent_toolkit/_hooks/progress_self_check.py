"""長時間の作業で、取得済みの根拠と残工程の照合を主体ごとに一定間隔で促す。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import time
import uuid
from typing import TYPE_CHECKING

from agent_toolkit._agents_server.progress_findings import (
    SELF_CHECK_INTERVAL_SECONDS,
    CheckStatus,
    ProgressCategory,
    assignment_status,
    clip_text,
    collect_progress_findings,
    current_restart,
    format_elapsed,
    observation_status,
    start_status,
    time_overruns,
    transfer_status,
    transfers,
)
from agent_toolkit._common.delegated_session import is_delegated
from agent_toolkit._common.session_state import PROCESS_WI_STATE_KEY, read_state, update_state
from agent_toolkit._hooks import notice as _notice
from agent_toolkit._hooks.agent_id import MAIN_AGENT_ID, is_main_agent_context, resolve_hook_agent_id
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._atk import lane_cleanup, lane_records
lazy from agent_toolkit._hooks import work_contract
lazy from agent_toolkit._hooks.notice_render import progress_self_check
lazy from agent_toolkit._hooks.notice_text import (
    PROGRESS_SELF_CHECK_DELEGATED,
    PROGRESS_SELF_CHECK_MAIN,
    PROGRESS_SELF_CHECK_RECORDS,
    PROGRESS_SELF_CHECK_REPEAT,
)

if TYPE_CHECKING:
    from agent_toolkit._atk.wi.formatters import NewWorkItem

__all__ = [
    "SELF_CHECK_INTERVAL_SECONDS",
    "STATE_KEY",
    "SOURCE",
    "CheckStatus",
    "ProgressCategory",
    "assignment_status",
    "claim_notice",
    "collect_progress_findings",
    "current_restart",
    "observation_status",
    "reset_notice",
    "start_status",
    "time_overruns",
    "transfer_status",
    "transfers",
]

STATE_KEY = "progress_self_check"
SOURCE = "progress-self-check"
_NOTICE_SCOPE = "progress_self_check"
_RESERVATION_SECONDS = 120
# 背景の`atk agents wait`は保持期間1hで1740秒（30分の60秒前）に返る。その完了通知で始まるターンを期日に含める。
_WAIT_RETURN_TOLERANCE_SECONDS = 60
_ORPHAN_KEEP_NOTICE_SECONDS = 24 * 60 * 60

_llm_notice = _notice_formatter(SOURCE)

_DETAIL_COMMAND = "atk run-script progress-check-detail"


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _answered_wi_text(session_id: str, rows: tuple[NewWorkItem, ...]) -> str:
    answered = [row.filename for row in rows if row.answered_inbox]
    if not answered:
        return ""
    return (
        f"\n[answered_uwi] 回答済みで未着手のUWI: {len(answered)}件（例 {answered[0]}）。"
        f"全件: `{_DETAIL_COMMAND} -- --session-id {session_id} --category answered_uwi`。"
        "`agent-toolkit:manage-wi/SKILL.md`「回答後の状態遷移」と"
        "`agent-toolkit:process-wi/SKILL.md`「処理中の取り込みと追加」を使う。"
        "処理中の主題を保留していた回答はこの回で反映し、それ以外はユーザーから要望がなければ次回に残す。\n"
    )


def answered_wi_notice(session_id: str) -> str:
    from agent_toolkit._atk.wi.listing import progress_new_wis  # pylint: disable=import-outside-toplevel

    if not read_state(session_id).get(PROCESS_WI_STATE_KEY):
        return ""
    try:
        rows = progress_new_wis(session_id)
    except (Exception, SystemExit) as error:  # noqa: BLE001  # 確認できない旨を本文に示して返す
        return (
            f"\n回答済みで未着手のUWIは未確認（{type(error).__name__}）。"
            "`atk wi list --configured-repos --type=uwi --state=inbox --answered=yes`で確認する。\n"
        )
    return _answered_wi_text(session_id, rows or ())


def _orphan_worktree_notice(cwd: object, now: float) -> tuple[str, str]:
    """登録外worktreeの件数の案内と、一覧を取得できなかったときの診断（詳細）を返す。 pyfltr: allow-comment"""
    if not isinstance(cwd, str) or not pathlib.Path(cwd).is_absolute():
        return "", ""
    try:
        repo = lane_cleanup.repository_at(pathlib.Path(cwd))
        if repo is None:
            return "", ""
        resources = lane_records.list_resources()
        if resources["errors"]:
            raise ValueError(resources["errors"][0]["reason"])
        rows = lane_cleanup.classify_orphans(repo, resources["records"], caller=pathlib.Path(cwd), now=now)
    except lane_records.record_errors() as error:
        return (
            f"\n登録外worktreeの一覧を取得できない（{type(error).__name__}）。"
            "`atk lane delete --list --repo <統合先worktree>`で診断を確認する。"
        ), f"登録外worktreeの一覧の診断: {type(error).__name__}: {clip_text(str(error))}"
    removable = sum(bool(row["worktree"] and row["removable"]) for row in rows)
    retained = sum(
        1
        for row in rows
        if row["worktree"]
        and not row["removable"]
        and row["reason"]
        and row["age_seconds"] is not None
        and row["age_seconds"] > _ORPHAN_KEEP_NOTICE_SECONDS
    )
    lines = []
    if removable:
        lines.append(f"回収可能な登録外worktree {removable}件。")
    if retained:
        lines.append(f"24時間を過ぎた保持候補 {retained}件。")
    if not lines:
        return "", ""
    lines.append("`atk lane delete --list --repo <統合先worktree>`でパスと理由を確認する。")
    return "".join(f"\n{line}" for line in lines), ""


def _contract_notice(session_id: str) -> str:
    path = work_contract.record_path(session_id)
    paths = work_contract.owned_contract_paths(session_id)
    texts = []
    for candidate in ([path] if path is not None else []) + sorted(paths - {path}):
        try:
            body = candidate.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            continue
        if warning := work_contract.length_notice(candidate, body):
            texts.append(f"\n{warning}")
    return "".join(texts)


def claim_notice(payload: dict, *, now: float | None = None, wait_return: bool = False) -> str | None:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    agent_id = resolve_hook_agent_id(payload)
    current_time = time.time() if now is None else now
    elapsed: float | None = None
    since_notice: float | None = None
    reservation = ""

    def update(state: dict) -> dict | None:
        nonlocal elapsed, since_notice, reservation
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
        elapsed = current_time - started_at
        if previous > started_at:
            since_notice = current_time - previous
        reservation = uuid.uuid4().hex
        entries[agent_id] = {**entry, "reservation": reservation, "reserved_at": current_time}
        state[STATE_KEY] = entries
        return state

    if not update_state(session_id, update) or elapsed is None:
        return None
    try:
        text = _render_notice(payload, session_id, agent_id, current_time, elapsed, since_notice)
    except Exception:
        finish_notice(session_id, agent_id, reservation, delivered=False)
        raise
    if not text:
        finish_notice(session_id, agent_id, reservation, delivered=False)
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


def finish_notice(session_id: str, agent_id: str, reservation: str, *, delivered: bool) -> None:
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
        if reserved_at is not None and delivered:
            entry["last_notified_at"] = reserved_at
        return state

    if not update_state(session_id, update) and matched and delivered:
        raise OSError("進捗点検の送達を記録できない")


def _render_notice(
    payload: dict,
    session_id: str,
    agent_id: str,
    current_time: float,
    elapsed: float,
    since_notice: float | None,
) -> str:
    main_agent = is_main_agent_context(payload)
    parent_notice = main_agent and not is_delegated(os.environ)
    instruction = PROGRESS_SELF_CHECK_MAIN if parent_notice else PROGRESS_SELF_CHECK_DELEGATED
    answered = answered_wi_notice(session_id) if parent_notice else ""
    orphans, orphan_details = _orphan_worktree_notice(payload.get("cwd"), current_time) if parent_notice else ("", "")
    contract = _contract_notice(session_id) if agent_id == MAIN_AGENT_ID else ""
    # 作業契約ごとの超過の案内と一覧の診断は件数と長さが変わるため詳細へ分け、求める点検を本文に残す。  pyfltr: allow-comment
    substance = instruction + PROGRESS_SELF_CHECK_RECORDS + orphans
    details = "\n".join(part.strip() for part in (contract, orphan_details) if part.strip())
    whole = contract + substance + orphan_details
    identity = f"{current_time}\n{whole}{answered}" if answered else whole
    with _notice.notice_cycle(session_id, _NOTICE_SCOPE, agent_id):
        text = _llm_notice(
            progress_self_check(
                elapsed=format_elapsed(elapsed) if elapsed >= 0 else None,
                previous=format_elapsed(since_notice) if since_notice is not None else None,
                substance=substance,
                answered=answered,
            ),
            tag="notice",
            repeat_identity=identity,
            details=details,
        )
        if text:
            return text
        return _llm_notice(
            PROGRESS_SELF_CHECK_REPEAT,
            tag="notice",
            subject="定期点検",
            repeat_identity=str(current_time),
        )
