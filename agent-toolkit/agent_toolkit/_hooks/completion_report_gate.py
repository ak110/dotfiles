"""送達前と終了時に残作業と報告の証拠を照合し、未処置なら続行に戻す。  pyfltr: allow-comment

`send_to_user`の`kind: "completion"`で送る完了報告は、送信側のPreToolUseが同じ前提を確かめる。

委譲先での実行可否: ユーザーへ報告するメインだけを対象とし、サブエージェント・委譲先とAntigravityは判定しない。
"""

import os
import re

from agent_toolkit._common.markdown_headings import without_literal_blocks
from agent_toolkit._common.send_to_user import COMPLETION_ENDING, is_completion, requests_decision
from agent_toolkit._hooks.agent_id import is_main_agent_context, resolve_hook_agent_id
from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
from agent_toolkit._hooks.notice import NoticeText, block_formatter, formatter
from agent_toolkit._hooks.stop_session import append_stop_log, parse_stop_session
lazy from agent_toolkit._atk.completion_correction import unresolved_corrections as read_unresolved_corrections
lazy from agent_toolkit._common import session_state
lazy from agent_toolkit._hooks import (
    agents_server_session_advisor,
    clock_claims,
    context_boundary,
    notice_text,
    run_skill_report_gate,
    skill_launch_advisor,
    work_contract,
)
lazy from agent_toolkit._hooks import completion_progress as progress
lazy from agent_toolkit._hooks.background_tasks import active_non_teammate_tasks, is_pending_async_work_from_payload
lazy from agent_toolkit._hooks.notice_render import (
    completion_ending_missing,
    completion_outstanding,
    completion_retained,
    completion_unresolved_correction,
    completion_unresolved_understanding,
)
lazy from agent_toolkit._hooks.notice_text import COMPLETION_DELEGATION_UNAVAILABLE, COMPLETION_NO_SESSION

_notice = formatter("completion_report_gate")

_RETAINED_SECTION = re.compile(r"^#{2,6}\s+(?:見送り|変更しなかったもの|変えずに残したもの|変更せず残したもの)\s*$")
_RETAINED_ITEM = re.compile(r"^\s*(?:[-*+] |\d+[.)] )(.+)$")
_RESOLVED_CHECK = re.compile(r"未確認(?:の状態|だった(?:点|事項))?(?:は|を)(?:すでに|既に)?解消(?:済み|した)")
_UNCHECKED = re.compile(
    r"未確認|要らなければ|可能性が高い|判断がつか(?:ない|ず)|確認(?:していない|せず)"
    r"|(?:現物を確認|実測|試験|検証|照合)すれば[^。！？\n]{0,60}(?:判定|判断|確認)できる"
)
_EXTERNAL = re.compile(r"(?:認可|権限|入力|環境|反映)(?:の不足|待ち|がな[いく])|続行できない理由[:：]")


def retained_item_notice(text: str) -> str:
    retained = False
    suspect = []
    for line in without_literal_blocks(text).splitlines():
        if line.startswith("#"):
            retained = bool(_RETAINED_SECTION.fullmatch(line))
        if retained and (match := _RETAINED_ITEM.fullmatch(line)):
            item = match[1]
            if _UNCHECKED.search(_RESOLVED_CHECK.sub("", item)) and not _EXTERNAL.search(item):
                suspect.append(item)
    if not suspect:
        return ""
    return _notice(
        completion_retained(item_count=len(suspect), first_item=suspect[0]),
        tag="warn",
        removable_cause=True,
        subject="\n".join(suspect),
    )


def unresolved_corrections(session_id: str) -> list[str]:
    return read_unresolved_corrections(work_contract.record_path(session_id))


def ending_notice(text: str) -> str:
    if text.rstrip().removesuffix("。").endswith(COMPLETION_ENDING.removesuffix("。")):
        return ""
    return _notice(completion_ending_missing(ending=COMPLETION_ENDING), tag="warn", removable_cause=True)


def _issue(
    payload: dict, session_id: str, text: str, *, sending: bool, entries: list[dict] | None = None
) -> tuple[dict, NoticeText | None]:
    state = session_state.read_state(session_id)
    result = progress.current(payload, state)
    if result is None or (not sending and active_non_teammate_tasks(payload.get("background_tasks"))):
        return {}, None
    if corrections := unresolved_corrections(session_id):
        result["checks"] = corrections
        return result, completion_unresolved_correction(lines=corrections)
    if topics := progress.unresolved_understanding(session_id):
        result["checks"] = topics
        return result, completion_unresolved_understanding(lines=topics)
    if checks := progress.unverified(session_id):
        result["checks"] = checks
        return result, notice_text.COMPLETION_VERIFY
    if result.get("recover"):
        return result, notice_text.COMPLETION_RECOVER
    try:
        if not sending and state.get("agents_server_sessions"):
            advice, _ = agents_server_session_advisor.stop_advice(payload, entries)
            if advice:
                result["checks"] = re.sub(r"（返却から [0-9]+ 秒）", "", advice.body)
                return result, advice
            pending = None
        else:
            pending = agents_server_session_advisor.outstanding_before_completion(session_id, resolve_hook_agent_id(payload))
    except Exception as error:  # noqa: BLE001 -- 状態照会の障害で送達や終了を止めない
        _log_check_error(session_id, "delegation", error)
        return result, COMPLETION_DELEGATION_UNAVAILABLE if sending else None
    if pending:
        result["checks"] = re.sub(r"（返却から [0-9]+ 秒）", "", pending)
        return result, completion_outstanding(pending=pending)
    if not result.get("call") or (not sending and is_pending_async_work_from_payload(payload, session_id, session_state=state)):
        return result, None
    filename = None
    if target := run_skill_report_gate._run_target(os.environ):
        if not sending:
            return result, None
        gap, filename = run_skill_report_gate.report_sync(target, local_only=True)
        if gap and not gap.confirmed_unsynced:
            return result, None
    elif state.get(session_state.PROCESS_WI_STATE_KEY) or result.get("filename") or context_boundary._is_orchestrator(payload):
        filename = result.get("filename", "")
    return result, progress.report_gap(payload, result, text, filename=filename, sending=sending)


def completion_prerequisite(payload: dict, session_id: str, text: object = None) -> str | None:
    if not session_id:
        return _notice(COMPLETION_NO_SESSION, tag="warn", removable_cause=False)
    repeat_id = str(payload.get("tool_use_id", ""))
    parts: list[str] = []
    try:
        _, issue = _issue(payload, session_id, text if isinstance(text, str) else "", sending=True)
    except Exception as error:  # noqa: BLE001 -- 送達前の照会失敗では送信を遮断しない
        _log_check_error(session_id, "prerequisite", error)
        issue = None
    if issue:
        parts.append(_notice(issue, tag="warn", removable_cause=True, repeat_identity=repeat_id))
    try:
        recurrence_issue = skill_launch_advisor.recurrence_preflight_warning(payload, text)
    except Exception as error:  # noqa: BLE001 -- 送達前の照会失敗では送信を遮断しない
        _log_check_error(session_id, "recurrence_preflight", error)
        recurrence_issue = None
    if recurrence_issue:
        parts.append(_notice(recurrence_issue, tag="warn", removable_cause=True, repeat_identity=repeat_id))
    return "\n\n".join(parts) if parts else None


def evaluate(payload_text: str, *, entries: list[dict] | None = None) -> tuple[str, str]:
    resolved = parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved
    if is_antigravity_payload(payload) or not is_main_agent_context(payload):
        return "approve", ""
    if progress.reserves_compaction(payload, entries):
        return "approve", ""
    text = payload.get("last_assistant_message")
    result, issue = _issue(payload, session_id, text if isinstance(text, str) else "", sending=False, entries=entries)
    if issue:
        return progress.continuation(payload, result, issue, subject=str(result.get("checks", "")), entries=entries)
    if payload.get("stop_hook_active") is not True and isinstance(text, str) and requests_decision(text):
        return "block", block_formatter("completion_report_gate")(notice_text.DECISION_REQUEST)
    if is_codex_payload(payload) or not isinstance(text, str) or not is_completion(text, None):
        return "approve", ""

    warning = None
    try:
        warning = "\n\n".join(
            part for part in (clock_claims.warning([text], payload), clock_claims.notation_warning([text])) if part
        )
    except Exception as error:  # noqa: BLE001 -- 時刻の照会が故障しても委譲状態の判定を返す
        _log_check_error(session_id, "clock", error)
    parts = (retained_item_notice(text), ending_notice(text), warning)
    body = "\n\n".join(part for part in parts if part)
    return ("notify", body) if body else ("approve", "")


def _log_check_error(session_id: str, check: str, error: Exception) -> None:
    append_stop_log(
        session_id, "check_error", {"check": f"completion_report_gate.{check}", "error": f"{type(error).__name__}: {error}"}
    )
