import time
from collections.abc import Mapping
from typing import Any, Literal, NamedTuple

from agent_toolkit._atk import launch_admission_port
from agent_toolkit._atk.loop import supervisor_limits, supervisor_records
from agent_toolkit._common import display_time, quota_failure, status_reader

UNREACHABLE = "照会できない"


class Wait(NamedTuple):
    text: str
    until: float | None = None


def _candidate_wait(state: Mapping[str, Any]) -> Wait | None:
    """待つ理由と期限は状態に持たず、スーパーバイザーの起動の判定と同じ表から求める。 pyfltr: allow-comment(判断の理由)"""
    requested = state.get("launch_payg")
    if isinstance(requested, Mapping) and requested.get("attempt") == state.get("launch_attempt"):
        return None
    if not state.get("supervisor_id") or state.get("orchestrator") and not state.get("pending_handoff"):
        return None
    now = time.time()
    admission = launch_admission_port.admissions()
    try:
        admissions = admission.evaluate("orchestrate", now=now)
        held = next((stop for stop in admission.connection_stops("orchestrate", now) if stop.waits), None)
    except OSError, ValueError, RuntimeError:
        return None
    if not admissions or any(item.reason is None for item in admissions):
        return None
    if held is not None:
        until = display_time.format_display_time(held.until)
        return Wait(f"利用上限の解除待ち（{held.limit_type or held.describe()}、{until}に起動を試す）", held.until)
    release = supervisor_limits.release(admissions)
    expected = "解除の見込みは不明"
    if release is not None:
        expected = f"最も早い解除の見込み {display_time.format_display_time(release)}"
    reasons = "、".join(supervisor_limits.refusals(admissions))
    return Wait(f"利用上限・残高不足で使える候補が無い（{reasons}。{expected}、理由が消え次第、起動を試す）", release)


def waits(state: Mapping[str, Any]) -> list[Wait]:
    found: list[Wait] = []
    if isinstance(until := state.get("failure_pause_until"), (int, float)):
        cause = f"原因: {cause}、" if (cause := state.get("failure_pause_cause")) else ""
        found.append(Wait(f"停止が続いたため起動を休止（{cause}{display_time.format_display_time(until)}に再び試す）", until))
    budget = state.get("budget_wait")
    if isinstance(budget, dict):
        name = budget.get("uwi")
        if budget.get("shared"):
            text = "Claudeの週予算不足。同じ従量課金アカウントの別の端末の上限も足りないため、利用枠の回復を待つ"
            found.append(Wait(f"{text}（すぐ再開するには、設定画面でアカウントの週予算を上げる）"))
        elif budget.get("declined"):
            text = f"Claudeの週予算不足。{name}に「許可する」だけの回答がないため、利用枠の回復を待つ"
            found.append(Wait(f"{text}（すぐ再開するには、設定画面の「一時指定」でこの端末のClaudeの週予算を上げる）"))
        else:
            question = f"（承認依頼: {name}）" if name else ""
            found.append(Wait("Claudeの週予算不足。承認すると上限を上げて再開する" + question))
    elif (wait := _candidate_wait(state)) is not None:
        found.append(wait)
    if isinstance(handoff := state.get("pending_handoff"), dict):
        found.append(Wait(f"交代の途中（理由: {handoff.get('reason') or '不明'}）"))
    if isinstance(dist := state.get("distribution_update_status"), dict) and dist.get("status") in {
        "failed",
        "no_candidate",
        "up_to_date",
    }:
        reason = dist.get("reason") or "理由不明"
        found.append(Wait(f"起動失敗時の配布物更新（{dist.get('status')}）: {reason}"))
    return found


def launch_waits(state: Mapping[str, Any]) -> list[str]:
    return [wait.text for wait in waits(state)]


def session_state(state: Mapping[str, Any]) -> tuple[str | None, Mapping[str, Any] | None]:
    owner, session = state.get("supervisor_id"), state.get("orchestrator")
    if not isinstance(session, str) or not session:
        return None, None
    if not isinstance(owner, str) or not owner:
        return UNREACHABLE, None
    snapshot = status_reader.load_root(owner, agents=(session,))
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
    found = waits(state)
    status: str | None = None
    usage_waiting = False
    usage_resets: str | None = None
    if not found:
        status, entry = session_state(state)
        if entry is not None:
            usage_waiting, usage_resets = usage_wait_resets(entry)
    label = classify([wait.text for wait in found], status, usage_waiting=usage_waiting)
    if label == "解除待ち":
        return f"{label} {usage_resets}" if usage_resets else label
    until = next((wait.until for wait in found if wait.until is not None), None)
    return label if until is None else f"{label} {display_time.format_display_time(until)}"
