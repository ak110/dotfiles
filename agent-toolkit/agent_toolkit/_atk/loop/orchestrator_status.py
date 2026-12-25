from collections.abc import Mapping
from typing import Any, Literal

from agent_toolkit._atk.loop import supervisor_payg, supervisor_records
from agent_toolkit._common import display_time, quota_failure, status_reader

UNREACHABLE = "照会できない"


def launch_waits(state: dict[str, Any]) -> list[str]:
    waits: list[str] = []
    if isinstance(until := state.get("failure_pause_until"), (int, float)):
        cause = f"原因: {cause}、" if (cause := state.get("failure_pause_cause")) else ""
        waits.append(f"停止が続いたため起動を休止（{cause}{display_time.format_display_time(until)}に再び試す）")
    budget = state.get("budget_wait")
    if isinstance(budget, dict):
        question = f"（承認依頼: {budget['uwi']}）" if budget.get("uwi") else ""
        waits.append("Claudeの週予算不足。設定変更で解除可能" + question)
    elif isinstance(until := state.get("launch_wait_until"), (int, float)):
        engines = "・".join(state.get("launch_wait_engines") or []) or "全engine"
        interval = supervisor_payg.CHECK_SECONDS // 60
        check = f"従量課金を{interval}分ごとに再確認"
        if isinstance(state.get("launch_wait_candidates"), list):
            check = f"他の候補と{check}"
        waits.append(
            f"利用上限・ペース保護で使える候補が無い（外した候補: {engines}、"
            f"{display_time.format_display_time(until)}に起動を試す、{check}）"
        )
    elif isinstance(until := state.get("usage_limit_until"), (int, float)):
        waits.append(f"利用上限の解除待ち（{display_time.format_display_time(until)}に起動を試す）")
    if isinstance(handoff := state.get("pending_handoff"), dict):
        waits.append(f"交代の途中（理由: {handoff.get('reason') or '不明'}）")
    if isinstance(dist := state.get("distribution_update_status"), dict) and dist.get("status") in {
        "failed",
        "no_candidate",
        "up_to_date",
    }:
        reason = dist.get("reason") or "理由不明"
        waits.append(f"起動失敗時の配布物更新（{dist.get('status')}）: {reason}")
    return waits


def session_state(state: Mapping[str, Any]) -> tuple[str | None, Mapping[str, Any] | None]:
    owner, session = state.get("supervisor_id"), state.get("orchestrator")
    if not isinstance(session, str) or not session:
        return None, None
    if not isinstance(owner, str) or not owner:
        return UNREACHABLE, None
    snapshot = status_reader.load_root(owner)
    if snapshot.failures:
        return UNREACHABLE, None
    entry = snapshot.sessions.get(session)
    if entry is None:
        return None, None
    return str(entry.get("status") or ""), entry


def usage_wait_resets(value: Mapping[str, Any]) -> tuple[bool, str | None]:
    error = value.get("api_error")
    if value.get("status") != "running" or not isinstance(error, Mapping) or error.get("type") != quota_failure.USAGE_LIMIT:
        return False, None
    resets = error.get("resets_at")
    if not isinstance(resets, str) or not resets.strip():
        return True, None
    formatted = display_time.format_display_iso(resets, unknown="")
    return True, formatted or None


def usage_wait(value: Mapping[str, Any]) -> str | None:
    waiting, resets_text = usage_wait_resets(value)
    if not waiting:
        return None
    error = value["api_error"]
    check = error.get("payg_check_at")
    parts = [str(error.get("limit_type") or "種類は不明")]
    parts.append(f"解除予定 {resets_text}" if resets_text is not None else "解除予定は不明")
    if isinstance(check, str) and check.strip():
        parts.append(f"{display_time.format_display_iso(check)}に従量課金での再開を確かめる")
    return f"利用上限の解除待ち（{'、'.join(parts)}）"


type Phase = Literal["起動待ち", "解除待ち", "動作中", "待機中", "停止"]


def classify(waits: list[str], status: str | None, *, usage_waiting: bool = False) -> Phase | None:
    if waits:
        return "起動待ち"
    if status in supervisor_records.ACTIVE_STATUSES:
        return "解除待ち" if usage_waiting else "動作中"
    if status is None or status == "completed":
        return "待機中"
    if status == UNREACHABLE:
        return None
    return "停止"


def orchestrator_display(state: dict[str, Any] | None, running: bool | None) -> str | None:
    if state is None or running is None:
        return None
    if not running:
        return "停止"
    waits = launch_waits(state)
    status: str | None = None
    usage_waiting = False
    usage_resets: str | None = None
    if not waits:
        status, entry = session_state(state)
        if entry is not None:
            usage_waiting, usage_resets = usage_wait_resets(entry)
    label = classify(waits, status, usage_waiting=usage_waiting)
    if label == "解除待ち":
        return f"{label} {usage_resets}" if usage_resets else label
    if waits:
        for key in ("failure_pause_until", "launch_wait_until", "usage_limit_until"):
            if isinstance(until := state.get(key), (int, float)):
                return f"{label} {display_time.format_display_time(until)}"
    return label
