"""常駐ループの無進捗を検知して警告する。セッションは終了しない。  pyfltr: allow-comment

委譲先での実行可否: 会話IDと呼出主体で判定し、委譲先では何もしない。
"""

import os

from agent_toolkit._hooks.notice import formatter
lazy from agent_toolkit._common.process_loop_session import is_identified_process_loop_session
lazy from agent_toolkit._common.session_state import read_state, update_state
lazy from agent_toolkit._hooks.agent_id import is_main_agent_context
lazy from agent_toolkit._hooks.background_tasks import is_pending_async_work
lazy from agent_toolkit._hooks.stop_session import append_stop_log
lazy from agent_toolkit._hooks.stop_session import parse_stop_session as _parse_stop_session
lazy from agent_toolkit._hooks.transcript_scan import has_tool_use_block, read_transcript_entries_cached

_warn = formatter("busy_loop_guard")
_THRESHOLD = 3


_COUNT_STATE_KEY = "stop_no_tool_turn_count"


_OBSERVED_STATE_KEY = "stop_observed_entry_count"


def _read_int_state(state: dict, key: str) -> int:
    value = state.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return 0
    return value


def _store(session_id: str, count: int, observed: int) -> None:

    def _update(state: dict) -> dict:
        state[_COUNT_STATE_KEY] = count
        state[_OBSERVED_STATE_KEY] = observed
        return state

    update_state(session_id, _update)


def is_target_session(session_id: str, payload: dict) -> bool:
    return is_identified_process_loop_session(session_id, os.environ) and is_main_agent_context(payload)


def evaluate(payload_text: str) -> tuple[str, str]:
    resolved = _parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved

    if not is_target_session(session_id, payload):
        append_stop_log(session_id, "approve_busy_loop_not_applicable", {})
        return "approve", ""

    raw_transcript = payload.get("transcript_path", "")
    transcript_path = raw_transcript if isinstance(raw_transcript, str) else ""
    if not transcript_path:
        append_stop_log(session_id, "approve_busy_loop_no_transcript", {})
        return "approve", ""

    entries = read_transcript_entries_cached(transcript_path)
    total = len(entries)
    state = read_state(session_id)
    observed = min(_read_int_state(state, _OBSERVED_STATE_KEY), total)
    count = _read_int_state(state, _COUNT_STATE_KEY)

    pending = is_pending_async_work(
        transcript_path,
        session_id,
        background_tasks=payload.get("background_tasks"),
        session_state=state,
    )
    if pending or has_tool_use_block(entries[observed:]):
        _store(session_id, 0, total)
        append_stop_log(session_id, "approve_busy_loop_progress", {"pending": pending})
        return "approve", ""

    count += 1
    if count < _THRESHOLD:
        _store(session_id, count, total)
        append_stop_log(session_id, "approve_busy_loop_below_threshold", {"count": count, "threshold": _THRESHOLD})
        return "approve", ""

    _store(session_id, 0, total)
    return "notify_user", _warn(
        f"ツール呼び出しも待機中の作業もないターンが{count}回続いた。",
        tag="warn",
        removable_cause=True,
        fix="作業が進まない理由を確認し、残る作業を進めるか、途中経過を報告して終了してください。",
    )
