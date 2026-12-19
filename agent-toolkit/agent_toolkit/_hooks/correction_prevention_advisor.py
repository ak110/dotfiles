"""是正を受けたturnの報告に、種類の語と要旨で始まる`再発防止:`の行がなければ、止めずに警告する。  pyfltr: allow-comment

是正の判定は`correction_evidence`の直近のturnと分類の行の読み方を共有し、記録を読めないときは警告しない。
言い回しによる見送りの検知（`norm_excuse_gate`）とは別に、行の有無と、`被覆`・`引き継ぎ`の要旨に所在の形があるかを見る。
所在の判定はAWIの保存時の検査と同じ`prevention_kinds.states_summary`を使い、所在の実在と要旨の妥当性は判定しない。

委譲先での実行可否: ユーザーが直接読むメインの最終応答と`send_to_user`の送達本文だけを判定し、
サブエージェント、委譲先、同じ記録を持たないCodexは対象外とする。
"""

import re
from collections.abc import Iterable

from agent_toolkit._common.completion_exit import delivered_messages, has_delivered_result
from agent_toolkit._common.correction_evidence import unquoted_lines
from agent_toolkit._common.prevention_kinds import KINDS_GUIDANCE, states_summary
from agent_toolkit._hooks.agent_id import is_main_agent_context, resolve_hook_agent_id
from agent_toolkit._hooks.stop_session import parse_stop_session
lazy from agent_toolkit._common import session_state
lazy from agent_toolkit._hooks import (
    agents_server_observations,
    background_task_outputs,
    background_tasks,
    skill_launch_advisor,
)
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice import resolve_notice, warning_formatter
lazy from agent_toolkit._hooks.notice_render import correction_prevention

_SOURCE = "correction_prevention_advisor"
_CAUSE = "correction_prevention"
_LABEL = re.compile(r"^\s*(?:[-*+][ \t]+|[0-9]+[.)][ \t]+)?[*_]*再発防止[*_]*[ \t]*[:：]")


def has_prevention_line(text: str) -> bool:
    """種類の語ごとに要旨が続く`再発防止:`の行が引用の外にあるかを返す。 pyfltr: allow-comment"""
    return any(
        (label := _LABEL.match(line)) is not None and states_summary(line[label.end() :]) for line in unquoted_lines(text)
    )


def _task_notification(entry: dict) -> bool:
    attachment = entry.get("attachment")
    if entry.get("type") == "attachment" and isinstance(attachment, dict):
        return attachment.get("commandMode") == "task-notification"
    message = entry.get("message")
    origin = entry.get("origin")
    if isinstance(origin, dict) and origin.get("kind") == "task-notification":
        return True
    if not entry.get("isMeta") or not isinstance(message, dict):
        return False
    content = message.get("content")
    return isinstance(content, str) and content.startswith("<task-notification>")


def _report_texts(final: str, entries: list[dict]) -> Iterable[str]:
    yield final
    for _, _, text in delivered_messages(entries):
        yield text
    before_notification = False
    for entry in reversed(entries):
        kind = entry.get("type")
        if kind == "attachment":
            if _task_notification(entry):
                before_notification = True
            continue
        if kind not in {"assistant", "user"}:
            continue
        if kind != "assistant":
            before_notification = _task_notification(entry)
            continue
        if not before_notification:
            continue
        before_notification = False
        message = entry.get("message")
        if not isinstance(message, dict) or message.get("stop_reason") not in (None, "end_turn"):
            continue
        content = message.get("content")
        if isinstance(content, list):
            blocks = [block for block in content if isinstance(block, dict)]
            if not any(block.get("type") == "tool_use" for block in blocks):
                yield "\n".join(
                    block["text"] for block in blocks if block.get("type") == "text" and isinstance(block.get("text"), str)
                )


def _has_pending_wait(payload: dict, session_id: str, path: str) -> bool:
    state = session_state.read_state(session_id)
    if agents_server_observations.pending_session_ids(state, resolve_hook_agent_id(payload), conversation_id=session_id):
        return True
    if background_tasks.pending_async_task_ids(path, session_id, background_tasks=payload.get("background_tasks")):
        return True
    return bool(background_task_outputs.pending_bash_task_ids(path, session_id))


def evaluate(payload_text: str) -> tuple[str, str]:
    resolved = parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved
    final = payload.get("last_assistant_message")
    path = payload.get("transcript_path")
    if (
        not session_id
        or payload.get("stop_hook_active") is True
        or not is_main_agent_context(payload)
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or not isinstance(final, str)
        or not isinstance(path, str)
        or not path
    ):
        return "approve", ""
    span = skill_launch_advisor.active_correction_span(path, final)
    if span is None:
        return "approve", ""
    if any(has_prevention_line(text) for text in _report_texts(final, span.entries)):
        resolve_notice(session_id, _SOURCE, _CAUSE)
        return "approve", ""
    if not span.has_mutation and not has_delivered_result(span.current_entries):
        return "approve", ""
    if _has_pending_wait(payload, session_id, path):
        return "approve", ""
    warning = warning_formatter(_SOURCE)(
        correction_prevention(kinds_guidance=KINDS_GUIDANCE),
        cause=_CAUSE,
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=span.human_id,
    )
    return ("notify", warning) if warning else ("approve", "")
