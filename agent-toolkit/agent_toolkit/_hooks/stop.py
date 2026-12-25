"""委譲先での実行可否: 各判定が適用可否を決めるため、エントリーポイントは除外しない。
旧実装の実機観測は`docs/development/audit-records-hooks-lifecycle.md`の
「agent-toolkit/agent_toolkit/_hooks/stop.py：未配送通知を次ターンへ返す：2026年10月10日」にある。
pyfltr: allow-comment(実行時に参照)
"""

import importlib
import os
import sqlite3
import sys
from typing import Any, Literal, TypedDict

from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._hooks import timing
lazy from agent_toolkit._atk.agents_exit_session import function_hook_paths
lazy from agent_toolkit._common import completion_exit
lazy from agent_toolkit._common.delegated_session import is_delegated
lazy from agent_toolkit._common.function_hook_requests import cleanup, enqueue
lazy from agent_toolkit._common.session_state import ends_with_report, read_state  # noqa: E402
lazy from agent_toolkit._hooks import completion_waits, delivered_repost_gate, run_skill_report_gate
lazy from agent_toolkit._hooks.agent_id import is_main_agent_context, resolve_hook_agent_id
lazy from agent_toolkit._hooks.background_tasks import pending_async_status
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice import begin_delivery, emit_response, notice_cycle
lazy from agent_toolkit._hooks.posttooluse import record_delivered_bash_completion
lazy from agent_toolkit._hooks.stop_session import append_stop_log
lazy from agent_toolkit._hooks.stop_session import parse_stop_session as _parse_stop_session
lazy from agent_toolkit._hooks.transcript_scan import read_stop_entries, stop_transcript_scope

CHECK_MODULE_NAMES = (
    "response_language_advisor",
    "run_skill_report_gate",
    "agents_server_session_advisor",
    "permission_denial_notice",
    "queued_notification_advisor",
    "completion_reminder",
)

CODEX_CHECK_MODULE_NAMES = (
    "response_language_advisor",
    "run_skill_report_gate",
    "completion_reminder",
)
_CODEX_BLOCKING_CHECKS = frozenset({"run_skill_report_gate", "completion_reminder"})


def _sync_background_snapshot(session_id: str, payload: dict, stages: timing.Stages) -> None:
    if not session_id or is_codex_payload(payload) or payload.get("agent_id"):
        return
    with stages.measure("background_snapshot"):
        cleanup(session_id)
        tasks = payload.get("background_tasks")
        if isinstance(tasks, list) and all(
            isinstance(task, dict) and all(isinstance(task.get(key), str) for key in ("id", "type", "status")) for task in tasks
        ):
            enqueue(session_id, "background_snapshot", {"ids": [task["id"] for task in tasks]})


SESSION_CRONS_NOTICE = (
    "セッション限りの予約タスク（`CronCreate`・`/loop`）が残り、`/exit`が確認画面で止まるため自動の終了を保留した。"
    "`CronList`で残る理由を確かめ、不要なら`CronDelete`で消してから終了をやり直す。"
)


def _has_session_crons(payload: dict) -> bool:
    crons = payload.get("session_crons")
    return isinstance(crons, list) and bool(crons)


def _hold_exit_request_for_crons(session_id: str, payload: dict) -> str | None:
    if (
        not session_id
        or not is_main_agent_context(payload)
        or is_antigravity_payload(payload)
        or not _has_session_crons(payload)
    ):
        return None
    paths = function_hook_paths(session_id)
    if paths is None:
        return None
    _, request = paths
    try:
        if request.read_text(encoding="utf-8") != "requested":
            return None
        atomic_write(request, "consumed")
    except (OSError, UnicodeError) as error:
        if not isinstance(error, FileNotFoundError):
            append_stop_log(session_id, "exit_request_error", {"error": str(error)})
        return None
    return SESSION_CRONS_NOTICE


COMPLETION_CRONS_NOTICE = (
    "完了報告は届いたが、セッション限りの予約タスク（`CronCreate`・`/loop`）が残り、`/exit`が確認画面で止まるため自動の終了を保留した。"
    "`CronList`で残る理由を確かめ、不要なら`CronDelete`で消してターンを終えると、そのまま終了する。完了報告は送り直さない。"
)


class StopHookSpecificOutput(TypedDict):
    hookEventName: Literal["Stop"]
    additionalContext: str


class StopHookResult(TypedDict, total=False):
    decision: Literal["block"]
    reason: str
    hookSpecificOutput: StopHookSpecificOutput
    terminalSequence: str
    systemMessage: str


def _append_exit_notice(result: StopHookResult, notice: str) -> None:
    result["systemMessage"] = "\n\n".join(filter(None, (str(result.get("systemMessage") or ""), notice)))
    output = result.get("hookSpecificOutput")
    if output is None:
        fresh_output: StopHookSpecificOutput = {"hookEventName": "Stop", "additionalContext": ""}
        result["hookSpecificOutput"] = fresh_output
        output = fresh_output
    output["additionalContext"] = "\n\n".join(filter(None, (output["additionalContext"], notice)))


def _completion_verdict(session_id: str, payload: dict) -> str | None:
    path = completion_exit.state_path(os.environ.get(completion_exit.LAUNCH_ENV, ""))
    if path is None or not session_id or payload.get("agent_id") or is_codex_payload(payload):
        return None
    state = completion_exit.read_state(path)
    status = state.get("status")
    if state.get("session") != session_id or status not in ("requested", "held", "approved"):
        return None
    try:
        call = _finished_report(session_id, payload)
        if call is not None and not _has_session_crons(payload):
            completion_exit.write_state(path, {**state, "status": "approved", "call": call})
        elif call is not None and status != "held":
            completion_exit.write_state(path, {**state, "status": "held"})
            return COMPLETION_CRONS_NOTICE
        else:
            path.unlink(missing_ok=True)
    except (OSError, ValueError, sqlite3.Error) as error:
        append_stop_log(session_id, "completion_exit_error", {"error": str(error)})
    return None


def _finished_report(session_id: str, payload: dict) -> str | None:
    source = payload.get("transcript_path")
    state = read_state(session_id)
    if (
        not isinstance(source, str)
        or completion_exit.DISABLE_ENV in os.environ
        or run_skill_report_gate.RUN_ID_ENV in os.environ
        or is_delegated(os.environ)
        or not ends_with_report(state)
        or completion_waits.waiting(payload, session_id, state)
    ):
        return None
    return next(reversed(completion_exit.current_reports(read_stop_entries(source), session=session_id)), None)


def evaluate(payload_text: str) -> StopHookResult:
    stages = timing.Stages()
    with stages.measure("stop_session"):
        resolved = _parse_stop_session(payload_text, lambda: None)
    session_id = ""
    payload: dict = {}
    if resolved is not None:
        session_id, payload = resolved
    with (
        stop_transcript_scope(payload.get("transcript_path")),
        notice_cycle(session_id, "stop", resolve_hook_agent_id(payload)),
    ):
        return _evaluate(payload_text, session_id, payload, stages)


def _evaluate(payload_text: str, session_id: str, payload: dict, stages: timing.Stages) -> StopHookResult:
    codex = is_codex_payload(payload)
    _sync_background_snapshot(session_id, payload, stages)

    source = payload.get("transcript_path")
    delivery = None
    if isinstance(source, str) and source and not (codex or is_antigravity_payload(payload)):
        try:
            with stages.measure("background_completion"):
                record_delivered_bash_completion(payload)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            append_stop_log(
                session_id, "check_error", {"check": "background_completion", "error": f"{type(exc).__name__}: {exc}"}
            )
        try:
            with stages.measure("current_turn_delivery"):
                delivery = delivered_repost_gate.current_turn_delivery(source)
        except Exception as exc:  # noqa: BLE001 -- 共通証拠の取得失敗で個別の終了判定を失わない
            append_stop_log(
                session_id, "check_error", {"check": "current_turn_delivery", "error": f"{type(exc).__name__}: {exc}"}
            )
    entries = delivery[0] if delivery is not None else []
    options: dict[str, dict[str, Any]] = {
        "agents_server_session_advisor": {"entries": entries},
    }

    notifications: list[str] = []
    user_messages: list[str] = []
    blocks: list[str] = []
    pending_completion = False
    for module_name in CODEX_CHECK_MODULE_NAMES if codex else CHECK_MODULE_NAMES:
        if module_name in {"agents_server_session_advisor", "completion_reminder"} and pending_completion:
            continue
        try:
            with stages.measure(module_name):
                module = importlib.import_module(f"agent_toolkit._hooks.{module_name}")
                decision, body = module.evaluate(payload_text, **options.get(module_name, {}))
        except Exception as exc:  # noqa: BLE001 -- 1判定の故障で他の通知を失わない
            append_stop_log(session_id, "check_error", {"check": module_name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if module_name == "run_skill_report_gate" and decision in {"block", "defer"}:
            pending_completion = True
        if decision == "notify" and body:
            notifications.append(body)
        elif decision == "notify_user" and body:
            user_messages.append(body)
        elif decision == "block" and body and (not codex or module_name in _CODEX_BLOCKING_CHECKS):
            blocks.append(body)

    with stages.measure("aggregate_result"):
        result: StopHookResult = {}
        if blocks:
            result["decision"] = "block"
            result["reason"] = "\n\n".join(blocks)
        if codex:
            user_messages.extend(notifications)
        else:
            if notifications:
                result["hookSpecificOutput"] = {
                    "hookEventName": "Stop",
                    "additionalContext": "\n\n".join(notifications),
                }
            elif (
                not blocks
                and session_id
                and not is_antigravity_payload(payload)
                and is_main_agent_context(payload)
                and _waits_for_input(session_id, payload)
            ):
                result["terminalSequence"] = "\a"
        if user_messages:
            result["systemMessage"] = "\n\n".join(user_messages)
    if not codex and not pending_completion:
        with stages.measure("completion_verdict"):
            verdict = None if blocks or notifications else _completion_verdict(session_id, payload)
            for notice in (verdict, _hold_exit_request_for_crons(session_id, payload)):
                if notice is not None:
                    _append_exit_notice(result, notice)
                    break
    timing.record_stages(payload, "stop", stages.rows)
    return result


def _waits_for_input(session_id: str, payload: dict) -> bool:
    if _has_session_crons(payload):
        return False
    try:
        source = payload.get("transcript_path")
        return pending_async_status(
            source if isinstance(source, str) else "",
            session_id,
            background_tasks=payload.get("background_tasks"),
            session_state=read_state(session_id),
        ) == "complete" and not completion_waits.has_running_delegations(session_id)
    except (OSError, ValueError, sqlite3.Error) as error:
        append_stop_log(session_id, "stop_bell_error", {"error": str(error)})
        return False


def main(payload_text: str) -> int:
    begin_delivery()
    emit_response(evaluate(payload_text))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.stdin.read()))
