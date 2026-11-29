from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING
lazy import hashlib

from agent_toolkit._hooks import notice
from agent_toolkit._hooks.message_format import llm_notice
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._common.atomic_file import atomic_write

if TYPE_CHECKING:
    from agent_toolkit._common.message_format import GeneratedMessage

NOTICE_BODY_CHARS = 3_000
HOOK_CONTEXT_CHARS = 6_000
OVER_LIMIT_MARKER = "hookの出力上限を超過。"
_REFERENCE_CHARS = 1_000


def _reference(full: str, session_id: str) -> tuple[str, bool]:
    try:
        if not session_id:
            return OVER_LIMIT_MARKER + "会話IDが無いため全文を保存できなかった。", False
        directory = managed_temp.resolve_session_temp(session_id)
        path = directory / f"hook-context-{hashlib.sha256(full.encode()).hexdigest()}.md"
        body = OVER_LIMIT_MARKER + f"全文: `{path}`。必要な通知を読むにはこのファイルを開いてください。"
        if len(body) > _REFERENCE_CHARS:
            return OVER_LIMIT_MARKER + "全文の保存先パスが長すぎるため参照を返せなかった。", False
        atomic_write(path, full)
    except (OSError, ValueError, managed_temp.ManagedTempError) as error:
        return OVER_LIMIT_MARKER + f"全文を保存できなかった（{type(error).__name__}）。", False
    return body, True


def _replacement(full: str, session_id: str, *, source: str = "hook", kind: str = "notice") -> str:
    body, saved = _reference(full, session_id)
    replacement = llm_notice(body, source, tag=kind)
    if len(replacement) > _REFERENCE_CHARS:
        replacement = llm_notice(body, "hook")
    if saved:
        notice.transfer_delivery(full, replacement)
    return replacement


def _bound_field(text: str, session_id: str, generated: Sequence[GeneratedMessage]) -> str:
    if len(text) <= NOTICE_BODY_CHARS:
        return text
    untracked = text
    for item in sorted(set(generated), key=lambda item: len(item.text), reverse=True):
        if item.text not in untracked:
            continue
        if len(item.body) > NOTICE_BODY_CHARS:
            text = text.replace(item.text, _replacement(item.text, session_id, source=item.source, kind=item.kind))
        untracked = untracked.replace(item.text, "")
    if len(untracked) > NOTICE_BODY_CHARS:
        return _replacement(text, session_id)
    return text


def bound_response(response: dict, session_id: str, generated: Sequence[GeneratedMessage] = ()) -> bool:
    fields = list(notice.model_context_fields(response))
    original = [owner[key] for owner, key in fields]
    bounded = [_bound_field(value, session_id, generated) for value in original]
    if len("\n\n".join(bounded)) > HOOK_CONTEXT_CHARS:
        index = next((i for i, (_, key) in enumerate(fields) if key == "ephemeralMessage"), None)
        if index is not None:
            fields[index][0]["ephemeralMessage"] = _replacement("\n\n".join(original[index:]), session_id)
            for owner, key in fields[index + 1 :]:
                del owner[key]
            response["injectSteps"] = [step for step in response["injectSteps"] if step]
            fields, original = fields[:index], original[:index]
        for (owner, key), value in zip(fields, original, strict=True):
            owner[key] = _replacement(value, session_id, kind="notice" if key == "additionalContext" else "block")
        return True
    for (owner, key), value in zip(fields, bounded, strict=True):
        owner[key] = value
    return bounded != original
