"""Stopの判定を実行して、通知と終了を止める判定を集約する。 pyfltr: allow-comment

委譲先での実行可否: 各判定が適用可否を決めるため、エントリーポイントは除外しない。

旧実装の実機観測は`docs/development/audit-records-hooks-lifecycle.md`の
「agent-toolkit/agent_toolkit/_hooks/stop.py：未配送通知を次ターンへ返す：2026年10月10日」にある。
"""

import importlib
import json
import os
import pathlib
import sys
import time
from typing import Any
lazy import asyncio

from agent_toolkit._common.agents_server_tools import MCP_NAMESPACES
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._hooks import timing
lazy from agent_toolkit._atk.agents_exit_session import function_hook_paths, is_rotation_exit_request
lazy from agent_toolkit._common import completion_exit, function_hook_requests
lazy from agent_toolkit._common.function_hook_requests import cleanup, enqueue
lazy from agent_toolkit._common.message_format import AUTO_INSERTED_ELEMENT, opening_tag
lazy from agent_toolkit._common.periodic_recheck import (
    LEGACY_PERIODIC_RECHECK_MARKER,
    PERIODIC_RECHECK_MARKER,
    PERIODIC_RECHECK_PROMPT,
)
lazy from agent_toolkit._common.process_loop_session import is_process_loop_session
lazy from agent_toolkit._common.send_to_user import is_completion
lazy from agent_toolkit._common.session_state import read_state  # noqa: E402  # pylint: disable=wrong-import-position
lazy from agent_toolkit._hooks import agents_server_observations, delivered_repost_gate
lazy from agent_toolkit._hooks.agent_id import is_main_agent_context, resolve_hook_agent_id
lazy from agent_toolkit._hooks.background_tasks import pending_async_status
lazy from agent_toolkit._hooks.background_tasks_notifications import queued_task_notification_contents
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice import begin_delivery, emit_response, notice_cycle
lazy from agent_toolkit._hooks.posttooluse import record_delivered_bash_completion
lazy from agent_toolkit._hooks.stop_session import append_stop_log
lazy from agent_toolkit._hooks.stop_session import parse_stop_session as _parse_stop_session
lazy from agent_toolkit._hooks.transcript_scan import read_stop_entries, read_stop_transcript, stop_transcript_scope
lazy from agent_toolkit._hooks.user_response_advisor import _human_prompt

CHECK_MODULE_NAMES = (
    "delivered_repost_gate",
    "response_language_advisor",
    "completion_report_gate",
    "busy_loop_guard",
    "run_skill_report_gate",
    "agents_server_session_advisor",
    "user_response_advisor",
    "permission_denial_notice",
    "process_loop_exit_gate",
    "queued_notification_advisor",
    "improvement_status_advisor",
    "norm_excuse_gate",
    "completion_exit_gate",
)

CODEX_CHECK_MODULE_NAMES = (
    "response_language_advisor",
    "run_skill_report_gate",
    "process_loop_exit_gate",
    "norm_excuse_gate",
)


_RECHECK_COLLECT_WAIT_SECONDS = 20
_RUNTIME_TOOLS = frozenset(prefix + "apply_runtime_changes" for prefix in MCP_NAMESPACES) | {
    "mcp__agent-toolkit__reconnect_mcp"
}
_RUNTIME_WAIT_MS = 60_000
_RUNTIME_RESULT_MARKER = opening_tag(AUTO_INSERTED_ELEMENT, {"source": "runtime-changes", "kind": "notice"})


def _write_recheck_verdict(session_id: str, payload: dict, stages: timing.Stages, stage: str, *, may_collect: bool) -> None:
    """同じ会話のmodへStopの非同期判定を渡す。サブエージェントとCodexは対象外。"""
    if not session_id or is_codex_payload(payload) or payload.get("agent_id"):
        return
    with stages.measure(f"{stage}_requests"):
        cleanup(session_id)
        tasks = payload.get("background_tasks")
        if isinstance(tasks, list) and all(
            isinstance(task, dict) and all(isinstance(task.get(key), str) for key in ("id", "type", "status")) for task in tasks
        ):
            enqueue(session_id, "background_snapshot", {"ids": [task["id"] for task in tasks]})
    with stages.measure(f"{stage}_paths"):
        paths = function_hook_paths(session_id)
    if paths is None:
        return
    marker, request = paths
    path = request.with_name(f"recheck-{session_id}.txt")
    try:
        with stages.measure(f"{stage}_marker"):
            if marker.read_text(encoding="utf-8") != "ready":
                return
        # 先に前回の判定を無効にする。読取失敗や判定例外から全終了を推定しない。
        path.write_text("unknown", encoding="utf-8")
        transcript = payload.get("transcript_path")
        if not may_collect or not isinstance(transcript, str) or not transcript:
            return
        with stages.measure(f"{stage}_transcript"):
            snapshot = read_stop_transcript(transcript)
        if snapshot is None:
            return
        with stages.measure(f"{stage}_validate_lines"):
            for position, line in enumerate(snapshot.lines):
                if position not in snapshot.entries_by_line and line.strip() and not isinstance(json.loads(line), dict):
                    return
        if not snapshot.entries_by_line:
            return
        with stages.measure(f"{stage}_pending_async"):
            status = pending_async_status(
                transcript,
                session_id,
                background_tasks=tasks,
                session_state=read_state(session_id),
            )
        path.write_text(status, encoding="utf-8")
    except FileNotFoundError:
        return
    except Exception as exc:  # noqa: BLE001 -- 回収判定の故障を他のStop判定から隔離する
        append_stop_log(session_id, "periodic_recheck_error", {"error": f"{type(exc).__name__}: {exc}"})
        return
    if status == "complete" and _holds_common_recheck_task(payload.get("session_crons")):
        with stages.measure(f"{stage}_collect"):
            _collect_recheck_before_idle(session_id)


def _rotation_exit_snapshot(session_id: str, payload: dict) -> tuple[pathlib.Path, str] | None:
    if not session_id or not is_main_agent_context(payload) or is_antigravity_payload(payload):
        return None
    paths = function_hook_paths(session_id)
    if paths is None:
        return None
    _, request = paths
    try:
        raw = request.read_text(encoding="utf-8")
        return (request, raw) if is_rotation_exit_request(raw) else None
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as error:
        append_stop_log(session_id, "rotation_exit_error", {"error": str(error)})
        return None


def _rotation_exit_verdict(session_id: str, payload: dict, snapshot: tuple[pathlib.Path, str] | None) -> None:
    if snapshot is None:
        return
    request, raw = snapshot
    try:
        if request.read_text(encoding="utf-8") != raw:
            return
        tasks = payload.get("background_tasks")
        verdict = request.with_name(f"rotation-verdict-{session_id}.txt")
        if not isinstance(tasks, list):
            atomic_write(verdict, f"unknown:{raw}")
        else:
            atomic_write(verdict, "unknown" if tasks else raw)
    except FileNotFoundError:
        return
    except (OSError, UnicodeError) as error:
        append_stop_log(session_id, "rotation_exit_error", {"error": str(error)})


def _completion_verdict(session_id: str, payload: dict) -> None:
    path = completion_exit.state_path(os.environ.get(completion_exit.LAUNCH_ENV, ""))
    if path is None or not session_id or payload.get("agent_id") or is_codex_payload(payload):
        return
    state = completion_exit.read_state(path)
    if state.get("session") != session_id or state.get("status") not in ("requested", "approved"):
        return
    try:
        source = payload.get("transcript_path")
        if (
            state.get("status") == "requested"
            and isinstance(source, str)
            and state.get("call") in completion_exit.current_reports(read_stop_entries(source), session=session_id)
            and pending_async_status(
                source, session_id, background_tasks=payload.get("background_tasks"), session_state=read_state(session_id)
            )
            == "complete"
        ):
            completion_exit.write_state(path, {**state, "status": "approved"})
        else:
            path.unlink(missing_ok=True)
    except (OSError, ValueError) as error:
        append_stop_log(session_id, "completion_exit_error", {"error": str(error)})


def _holds_common_recheck_task(crons: object) -> bool:
    return isinstance(crons, list) and any(
        isinstance(cron, dict) and cron.get("prompt") == PERIODIC_RECHECK_PROMPT for cron in crons
    )


def _collect_recheck_before_idle(session_id: str) -> None:
    """全待機の終了を判定したStopの中で、modに共通promptの定期再確認taskを回収させる。

    Claude Codeはターンの実行中に発火時刻を迎えたcronを保留し、ターンの終了直後のidleで発火させる。
    ターンの終了後（`turn.complete`）の回収はこの発火に間に合わず、確認する対象の無いターンが1回始まる。
    Stopが終わるまでターンはidleにならないため、Stopの中で回収を終えればこの発火は起きない。
    削除できなかった場合は、`turn.complete`の回収が再評価して警告を届ける。
    """
    try:
        asyncio.run(
            function_hook_requests.request(session_id, "periodic_recheck_collect", {}, timeout=_RECHECK_COLLECT_WAIT_SECONDS)
        )
    except (OSError, ValueError) as exc:
        append_stop_log(session_id, "periodic_recheck_collect_error", {"error": f"{type(exc).__name__}: {exc}"})


def _runtime_reserved(entries: list[dict]) -> bool:
    result_index = next(
        (
            index
            for index in range(len(entries) - 1, -1, -1)
            if (text := delivered_repost_gate.turn_prompt(entries[index])) and text.lstrip().startswith(_RUNTIME_RESULT_MARKER)
        ),
        -1,
    )
    calls: set[str] = set()
    now = time.time() * 1000
    for entry, block in completion_exit.conversation_tool_blocks(entries[result_index + 1 :]):
        if (
            block.get("type") == "tool_use"
            and isinstance(name := block.get("name"), str)
            and name in _RUNTIME_TOOLS
            and isinstance(call := block.get("id"), str)
        ):
            calls.add(call)
        elif (
            block.get("type") == "tool_result"
            and isinstance(call := block.get("tool_use_id"), str)
            and call in calls
            and (receipt := completion_exit.ui_receipt(entry, block)) is not None
            and isinstance(apply_by := receipt.get("applyBy"), (float, int))
            and now < apply_by <= now + _RUNTIME_WAIT_MS
        ):
            return True
    return False


def _intermission(payload: dict, session_id: str, delivery: tuple[list[dict], bool | None], *, runtime_reserved: bool) -> bool:
    """報告なしで区切り、待機や予約済み反映の後に再開する根拠を返す。 pyfltr: allow-comment"""
    last = payload.get("last_assistant_message")
    if isinstance(last, str) and last.strip() not in ("", "…"):
        return False
    entries, _ = delivery
    turn_start = 0
    prompt = ""
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if delivered_repost_gate.turn_boundary(entry):
            turn_start = index + 1
            text = delivered_repost_gate.turn_prompt(entry)
            if text is not None and _human_prompt(entry, text) is None:
                prompt = text.lstrip()
            break
    turn = entries[turn_start:]
    if completion_exit.reports(turn, session=session_id) or any(
        is_completion(text, None) for _, _, text in delivered_repost_gate.delivered_messages(turn)
    ):
        return False
    if runtime_reserved:
        return bool(prompt) and delivery[1] is None
    if delivery[1] is not None:
        return False
    if queued_task_notification_contents(entries) and prompt:
        return True
    if not prompt.startswith((PERIODIC_RECHECK_MARKER, LEGACY_PERIODIC_RECHECK_MARKER, "<task-notification>")):
        return False
    source = payload.get("transcript_path")
    if not isinstance(source, str):
        return False
    state = read_state(session_id)
    if (
        pending_async_status(source, session_id, background_tasks=payload.get("background_tasks"), session_state=state)
        == "pending-background"
    ):
        return True
    pending = agents_server_observations.pending_session_ids(state, "main", conversation_id=session_id)
    retained = agents_server_observations.retained_running_session_ids(state, "main")
    return bool(agents_server_observations.own_waited_session_ids([*pending, *retained]))


def evaluate(payload_text: str) -> dict[str, object]:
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


def _evaluate(payload_text: str, session_id: str, payload: dict, stages: timing.Stages) -> dict[str, object]:
    codex = is_codex_payload(payload)
    # 点検中に新ターンが始まっても、受け取った一覧を新しい要求には使わない。  # pyfltr: allow-comment
    rotation_snapshot = None if codex else _rotation_exit_snapshot(session_id, payload)
    with stages.measure("recheck_reset"):
        _write_recheck_verdict(session_id, payload, stages, "recheck_reset", may_collect=False)

    source = payload.get("transcript_path")
    delivery = None
    quiet_intermission = False
    runtime_reserved = False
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
            with stages.measure("intermission"):
                runtime_reserved = not payload.get("agent_id") and _runtime_reserved(delivery[0])
                quiet_intermission = _intermission(payload, session_id, delivery, runtime_reserved=runtime_reserved)
        except Exception as exc:  # noqa: BLE001 -- 共通証拠の取得失敗で個別の終了判定を失わない
            append_stop_log(session_id, "check_error", {"check": "intermission", "error": f"{type(exc).__name__}: {exc}"})
    entries = delivery[0] if delivery is not None else []
    options: dict[str, dict[str, Any]] = {
        "delivered_repost_gate": {"quiet_intermission": quiet_intermission},
        "agents_server_session_advisor": {"entries": entries},
        "norm_excuse_gate": {"entries": entries},
    }

    notifications: list[str] = []
    user_messages: list[str] = []
    blocks: list[str] = []
    for module_name in CODEX_CHECK_MODULE_NAMES if codex else CHECK_MODULE_NAMES:
        if module_name == "process_loop_exit_gate" and runtime_reserved:
            continue
        try:
            with stages.measure(module_name):
                module = importlib.import_module(f"agent_toolkit._hooks.{module_name}")
                decision, body = module.evaluate(payload_text, **options.get(module_name, {}))
        except Exception as exc:  # noqa: BLE001 -- 1判定の故障で他の通知を失わない
            append_stop_log(session_id, "check_error", {"check": module_name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if decision == "notify" and body:
            notifications.append(body)
        elif decision == "notify_user" and body:
            user_messages.append(body)
        elif decision == "block" and body:
            blocks.append(body)

    with stages.measure("aggregate_result"):
        result: dict[str, object] = {}
        if codex:
            user_messages.extend(notifications)
        else:
            if blocks:
                result["decision"] = "block"
                result["reason"] = "\n\n".join(blocks)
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
    if not codex:
        with stages.measure("rotation_exit_verdict"):
            _rotation_exit_verdict(session_id, payload, rotation_snapshot)
        with stages.measure("completion_verdict"):
            _completion_verdict(session_id, payload)
        with stages.measure("recheck_verdict"):
            _write_recheck_verdict(session_id, payload, stages, "recheck_verdict", may_collect=True)
    timing.record_stages(payload, "stop", stages.rows)
    return result


def _waits_for_input(session_id: str, payload: dict) -> bool:
    try:
        if is_process_loop_session(session_id, os.environ):
            return False
        source = payload.get("transcript_path")
        return (
            pending_async_status(
                source if isinstance(source, str) else "",
                session_id,
                background_tasks=payload.get("background_tasks"),
                session_state=read_state(session_id),
            )
            == "complete"
        )
    except (OSError, ValueError) as error:
        append_stop_log(session_id, "stop_bell_error", {"error": str(error)})
        return False


def main(payload_text: str) -> int:
    begin_delivery()
    emit_response(evaluate(payload_text))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.stdin.read()))
