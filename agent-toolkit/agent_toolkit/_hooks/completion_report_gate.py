"""作業完了報告で未回収の委譲結果、作業契約に残る未処理の是正と時刻の記述を警告する。  pyfltr: allow-comment

`send_to_user`の`kind: "completion"`で送る完了報告は、送信側のPreToolUseが同じ前提を確かめる。

委譲先での実行可否: ユーザーへ報告するメインだけを対象とし、サブエージェント・委譲先とAntigravityは判定しない。
"""

import re

from agent_toolkit._common.markdown_headings import without_literal_blocks
from agent_toolkit._common.send_to_user import COMPLETION_ENDING, is_completion
from agent_toolkit._hooks.agent_id import is_main_agent_context, resolve_hook_agent_id
from agent_toolkit._hooks.host import is_antigravity_payload
from agent_toolkit._hooks.notice import formatter
from agent_toolkit._hooks.stop_session import append_stop_log, parse_stop_session
lazy from agent_toolkit._common.markdown_headings import h2_section_bodies
lazy from agent_toolkit._hooks import agents_server_session_advisor, clock_claims, work_contract
lazy from agent_toolkit._hooks.notice_render import (
    completion_ending_missing,
    completion_outstanding,
    completion_retained,
    completion_unresolved_correction,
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
# `agent-toolkit:work-contract/SKILL.md`「記録する内容」が定める完遂事項の行。  pyfltr: allow-comment
_UNRESOLVED_CORRECTION = re.compile(r"^\s*[-*+]\s+未処理の是正[:：]\s*(.*\S)\s*$")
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
    """作業契約の「完遂事項」に残る`- 未処理の是正:`の行の内容を返す。読めない契約は空とする。  pyfltr: allow-comment"""
    path = work_contract.record_path(session_id)
    try:
        body = path.read_text(encoding="utf-8") if path is not None and path.is_file() else ""
    except OSError, UnicodeError:
        return []
    return [
        match[1]
        for heading, lines in h2_section_bodies(body)
        if heading == "完遂事項"
        for line in without_literal_blocks("\n".join(lines)).splitlines()
        if (match := _UNRESOLVED_CORRECTION.fullmatch(line))
    ]


def ending_notice(text: str) -> str:
    if text.rstrip().removesuffix("。").endswith(COMPLETION_ENDING.removesuffix("。")):
        return ""
    return _notice(completion_ending_missing(ending=COMPLETION_ENDING), tag="warn", removable_cause=True)


def completion_prerequisite(payload: dict, session_id: str) -> str | None:
    if not session_id:
        return _notice(COMPLETION_NO_SESSION, tag="warn", removable_cause=False)
    parts = []
    if corrections := unresolved_corrections(session_id):
        # 通知済みでも試行ごとに判定し、行が残る間は事前確認が未送信を返し続けるようにする。  pyfltr: allow-comment
        identity = payload.get("tool_use_id")
        parts.append(
            _notice(
                completion_unresolved_correction(lines=corrections),
                tag="warn",
                removable_cause=True,
                subject="unresolved_correction",
                repeat_identity="\n".join([identity if isinstance(identity, str) else "", *corrections]),
            )
        )
    try:
        pending = agents_server_session_advisor.outstanding_before_completion(session_id, resolve_hook_agent_id(payload))
    except Exception as error:  # noqa: BLE001 -- 状態照会の障害で送達や終了を止めない
        _log_check_error(session_id, "delegation", error)
        parts.append(_notice(COMPLETION_DELEGATION_UNAVAILABLE, tag="warn", removable_cause=False))
    else:
        if pending:
            parts.append(
                _notice(
                    completion_outstanding(pending=pending),
                    tag="warn",
                    removable_cause=True,
                )
            )
    return "\n\n".join(part for part in parts if part) or None


def evaluate(payload_text: str) -> tuple[str, str]:
    resolved = parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved
    if is_antigravity_payload(payload) or not is_main_agent_context(payload):
        return "approve", ""
    text = payload.get("last_assistant_message")
    if not isinstance(text, str) or not is_completion(text, None):
        return "approve", ""

    prerequisite = completion_prerequisite(payload, session_id)
    warning = None
    try:
        warning = "\n\n".join(
            part for part in (clock_claims.warning([text], payload), clock_claims.notation_warning([text])) if part
        )
    except Exception as error:  # noqa: BLE001 -- 時刻の照会が故障しても委譲状態の判定を返す
        _log_check_error(session_id, "clock", error)
    parts = (prerequisite, retained_item_notice(text), ending_notice(text), warning)
    body = "\n\n".join(part for part in parts if part)
    return ("notify", body) if body else ("approve", "")


def _log_check_error(session_id: str, check: str, error: Exception) -> None:
    append_stop_log(
        session_id, "check_error", {"check": f"completion_report_gate.{check}", "error": f"{type(error).__name__}: {error}"}
    )
