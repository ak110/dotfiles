"""同じ依頼に属する未処置、確定した成果、送達の順に終了条件を照合する。  pyfltr: allow-comment"""

from __future__ import annotations

import hashlib
import re

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.completion_correction import outstanding_items
lazy from agent_toolkit._common import completion_exit, session_state
lazy from agent_toolkit._common.markdown_headings import without_literal_blocks
lazy from agent_toolkit._common.send_to_user import COMPLETION_ENDING, is_completion
lazy from agent_toolkit._hooks import notice, notice_text, termination_evidence_state, work_contract
lazy from agent_toolkit._hooks.host import is_codex_payload
lazy from agent_toolkit._hooks.transcript_scan import read_stop_entries

_UNVERIFIED = re.compile(r"^\s*[-*+]\s+未検証[:：]\s*(.*\S)\s*$")
_UNRESOLVED_UNDERSTANDING = re.compile(r"^\s*[-*+]\s+未解決の認識確認[:：]\s*(.*\S)\s*$")
_FIELD = re.compile(r"^#{2,6}\s+")
_APPROVE = ("approve", "")


def current(payload: dict, state: dict) -> dict | None:
    """中止・置換・待機・続行不能はNone、成果未確定なら呼び出しの識別子を返さない。  pyfltr: allow-comment"""
    data = state.get(termination_evidence_state.STATE_KEY)
    if not isinstance(data, dict) or data.get("session_id") != payload["session_id"] or data.get("version") != 1:
        return {}
    latest = data.get("last_human_input", data.get("last_input"))
    pair = termination_evidence_state._current_work(data)
    if not pair:
        return {"input": latest}
    identifier, work = pair
    if work.get("decisions") and identifier not in dict(termination_evidence_state.pending_work(payload)):
        return None
    result = work.get("result")
    evidence = {"work": identifier, "input": latest}
    if "recovery_input" in work and work["recovery_input"] == latest:
        evidence["recover"] = True
    if isinstance(result, dict) and result.get("input") == latest and result.get("call"):
        evidence.update(result)
    return evidence


def unresolved_understanding(session_id: str) -> list[str]:
    return outstanding_items(work_contract.record_path(session_id), _UNRESOLVED_UNDERSTANDING)


def unverified(session_id: str) -> list[str]:
    return outstanding_items(work_contract.record_path(session_id), _UNVERIFIED)


def _filled_fields(text: str) -> bool:
    lines = without_literal_blocks(text.lstrip()).splitlines()
    content = False
    for line in lines[1:] if lines and _FIELD.match(lines[0]) else lines:
        value = line.strip()
        if _FIELD.match(value):
            if not content:
                return False
            content = False
        elif value.removesuffix("。") != COMPLETION_ENDING.removesuffix("。") and any(c.isalnum() for c in value):
            content = True
    return content


def _reports(payload: dict, call: str) -> list[str]:
    source = payload.get("transcript_path")
    if not isinstance(source, str) or not source or is_codex_payload(payload):
        return []
    entries = read_stop_entries(source)
    start = completion_exit.current_turn_start(entries)
    for index in range(len(entries) - 1, start - 1, -1):
        content = entries[index].get("message", {})
        blocks = content.get("content") if isinstance(content, dict) else None
        if isinstance(blocks, list) and any(isinstance(b, dict) and b.get("tool_use_id") == call for b in blocks):
            start = index + 1
            break
    return list(completion_exit.current_reports(entries[start:], session=payload["session_id"]).values())


def report_gap(
    payload: dict, result: dict, text: str, *, filename: str | None = None, sending: bool = False
) -> notice.NoticeText | None:
    call = result.get("call")
    if not call:
        return None
    if filename == "":
        return notice_text.COMPLETION_SAVE

    def valid(body: str, *, completion: bool) -> bool:
        if filename:
            return filename in body
        return (completion or is_completion(body, None)) and _filled_fields(body)

    if any(valid(body, completion=True) for body in _reports(payload, call)):
        return notice_text.COMPLETION_SENT if sending else None
    if valid(text, completion=sending):
        return None
    return notice_text.COMPLETION_FILENAME if filename else notice_text.COMPLETION_REPORT


def reserves_compaction(payload: dict, entries: list[dict] | None = None) -> bool:
    if is_codex_payload(payload):
        return False
    if entries is None:
        source = payload.get("transcript_path")
        if not isinstance(source, str) or not source:
            return False
        entries = read_stop_entries(source)
    return completion_exit.turn_reserves_compaction(entries)


def continuation(
    payload: dict,
    result: dict,
    issue: notice.NoticeText,
    *,
    subject: str = "",
    entries: list[dict] | None = None,
) -> tuple[str, str]:
    if reserves_compaction(payload, entries):
        return _APPROVE
    session = payload["session_id"]
    reason = notice.block_formatter("completion_report_gate")(issue, check=Check.MISTAKE)
    identity = hashlib.sha256(
        str((result.get("work"), result.get("input"), subject, issue.fix if subject else reason)).encode()
    ).hexdigest()
    state = session_state.read_state(session)
    previous = state.get("completion_stop", {}).get("main", [])
    if identity in previous or (payload.get("stop_hook_active") is True and not previous):
        return "defer", ""
    notice.stage_delivery(reason, session, "completion_stop", "main", identity, replace=True)
    return "block", reason


def run_result(payload: dict, filename: str, *, entries: list[dict] | None = None) -> tuple[str, str]:
    if reserves_compaction(payload, entries):
        return _APPROVE
    state = session_state.read_state(payload["session_id"])
    result = current(payload, state)
    text = payload.get("last_assistant_message")
    if result and (issue := report_gap(payload, result, text if isinstance(text, str) else "", filename=filename)):
        return continuation(payload, result, issue, subject=filename, entries=entries)
    return _APPROVE
