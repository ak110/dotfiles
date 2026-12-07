from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
lazy import hashlib
lazy from collections.abc import Callable, Sequence

from agent_toolkit._hooks import notice
from agent_toolkit._hooks.message_format import llm_notice
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._hooks import notice_render, notice_text

if TYPE_CHECKING:
    from pathlib import Path

    from agent_toolkit._common.message_format import GeneratedMessage

NOTICE_BODY_CHARS = 3_000
HOOK_CONTEXT_CHARS = 6_000
_REFERENCE_CHARS = 1_000
_BLOCK_INLINE_LIMIT = 1_000


def save_if_missing(path: Path, full: str, write: Callable[[Path, str], None]) -> None:
    if not path.is_file():
        write(path, full)


def _encoded_size(text: str) -> int:
    return len(text.encode("utf-8"))


def _reason_and_recovery_excerpt(text: str, limit: int, *, size: Callable[[str], int]) -> str:
    first, _, rest = text.strip().partition("\n")
    if first.startswith("<atk-auto "):
        first, _, rest = rest.partition("\n")
    tail = rest.rstrip().removesuffix("</atk-auto>").rstrip()
    _, marker, fix = tail.rpartition("\n次の操作: ")
    tail = marker.lstrip() + fix if marker else tail.rpartition("\n")[2]

    def prefix(part: str) -> str:
        while size(part) > limit // 3:
            part = part[: max(0, len(part) * (limit // 3) // size(part))]
        return part

    return llm_notice("\n…\n".join(filter(None, (prefix(first), prefix(tail)))), "hook", tag="block")


def split_block(
    text: str, generated: Sequence[GeneratedMessage], *, limit: int = _BLOCK_INLINE_LIMIT, utf8: bool = False
) -> tuple[str, str]:
    size = _encoded_size if utf8 else len
    if size(text) <= limit:
        return text, ""
    untracked = text
    blocks = []
    for item in sorted(set(generated), key=lambda item: len(item.text), reverse=True):
        if item.text not in untracked:
            continue
        untracked = untracked.replace(item.text, "")
        if item.kind == "block":
            blocks.append(item.text)
    blocks.sort(key=text.index)
    raw_reason = untracked.strip()
    if not blocks:
        return _reason_and_recovery_excerpt(raw_reason or text, limit, size=size), text

    inline = []
    details = text
    if raw_reason:
        inline.append(_reason_and_recovery_excerpt(raw_reason, limit // 2, size=size))
    for block in blocks:
        if size("\n\n".join([*inline, block])) <= limit:
            inline.append(block)
            details = details.replace(block, "")
    if not inline:
        return _reason_and_recovery_excerpt(blocks[0], limit, size=size), text
    return "\n\n".join(inline), details.strip()


@dataclass(frozen=True)
class _Reference:
    preview: str
    full: str
    path: Path
    source: str
    kind: str

    def deliver(self) -> str:
        try:
            save_if_missing(self.path, self.full, atomic_write)
        except (OSError, ValueError) as error:
            return llm_notice(
                notice_render.hook_output_save_failed(error_type=type(error).__name__), self.source, tag=self.kind
            )
        notice.transfer_delivery(self.full, self.preview)
        return self.preview


def _reference(full: str, session_id: str, *, source: str = "hook", kind: str = "notice") -> str | _Reference:
    if not session_id:
        return llm_notice(notice_text.HOOK_OUTPUT_NO_SESSION_NOTICE, source, tag=kind)
    try:
        directory = managed_temp.resolve_session_temp(session_id)
        path = directory / f"hook-context-{hashlib.sha256(full.encode()).hexdigest()}.md"
    except (OSError, ValueError, managed_temp.ManagedTempError) as error:
        return llm_notice(notice_render.hook_output_save_failed(error_type=type(error).__name__), source, tag=kind)
    preview = llm_notice(notice_render.hook_output_reference(path=str(path)), source, tag=kind)
    if len(preview) > _REFERENCE_CHARS:
        return llm_notice(notice_text.HOOK_OUTPUT_PATH_TOO_LONG_NOTICE, "hook", tag="notice")
    return _Reference(preview, full, path, source, kind)


def _middle_elided(line: str, limit: int) -> str:
    return line if len(line) <= limit else f"{line[: limit // 2]}…{line[-(limit // 2) :]}"


def _notice_excerpt(item: GeneratedMessage) -> str:
    """先頭の行（求める操作）と`次の操作:`の行を残す。長い行は値の後の案内も残るよう中央を省く。  pyfltr: allow-comment"""
    lines = item.body.strip().splitlines() or [""]
    kept = [_middle_elided(lines[0], _BLOCK_INLINE_LIMIT // 3)]
    if next_action := next((line for line in reversed(lines[1:]) if line.startswith("次の操作: ")), None):
        kept.append(_middle_elided(next_action, _BLOCK_INLINE_LIMIT // 3))
    return llm_notice("\n…\n".join(kept), item.source, tag=item.kind)


def _kept_notices(text: str, generated: Sequence[GeneratedMessage]) -> str:
    """欄全体を退避する時も、短い通知は全文、長い通知は先頭の行と次の操作を欄に残す。  pyfltr: allow-comment"""
    kept: list[str] = []
    for item in sorted({item for item in generated if item.text in text}, key=lambda item: text.index(item.text)):
        part = item.text if len(item.text) <= _BLOCK_INLINE_LIMIT // 2 else _notice_excerpt(item)
        if len("\n\n".join([*kept, part])) <= _BLOCK_INLINE_LIMIT:
            kept.append(part)
    return "\n\n".join(kept)


def _collapse(
    text: str, session_id: str, generated: Sequence[GeneratedMessage], *, block: bool = False
) -> list[str | _Reference]:
    inline, details = split_block(text, generated) if block else (_kept_notices(text, generated), text)
    parts: list[str | _Reference] = [inline, "\n\n"] if inline and details else [inline] if inline else []
    if details:
        parts.append(_reference(details, session_id))
    return parts


def _bound_field(text: str, session_id: str, generated: Sequence[GeneratedMessage], *, block: bool) -> list[str | _Reference]:
    if len(text) <= NOTICE_BODY_CHARS:
        return [text]
    untracked = text
    oversized = []
    for item in sorted(set(generated), key=lambda item: len(item.text), reverse=True):
        if item.text not in untracked:
            continue
        untracked = untracked.replace(item.text, "")
        if len(item.body) > NOTICE_BODY_CHARS:
            if block and item.kind == "block":
                return _collapse(text, session_id, generated, block=True)
            oversized.append(item)
    if len(untracked) > NOTICE_BODY_CHARS:
        return _collapse(text, session_id, generated, block=block)
    parts: list[str | _Reference] = [text]
    for item in oversized:
        reference = _reference(item.text, session_id, source=item.source, kind=item.kind)
        replacement = [_notice_excerpt(item), "\n", reference]
        parts = [piece for part in parts for piece in _replace(part, item.text, replacement)]
    return parts


def _replace(part: str | _Reference, text: str, replacement: list[str | _Reference]) -> list[str | _Reference]:
    if not isinstance(part, str) or text not in part:
        return [part]
    head, *tail = part.split(text)
    pieces: list[str | _Reference] = [head]
    for fragment in tail:
        pieces.extend((*replacement, fragment))
    return pieces


def _is_block(response: dict, owner: dict, key: str) -> bool:
    return (
        key == "reason"
        and response.get("decision") in ("block", "deny")
        or key == "permissionDecisionReason"
        and owner.get("permissionDecision") == "deny"
        or key == "message"
        and owner.get("behavior") == "deny"
    )


def bound_response(response: dict, session_id: str, generated: Sequence[GeneratedMessage] = ()) -> bool:
    fields = list(notice.model_context_fields(response))
    originals = [owner[key] for owner, key in fields]
    blocks = [_is_block(response, owner, key) for owner, key in fields]
    plans = [_bound_field(text, session_id, generated, block=block) for text, block in zip(originals, blocks, strict=True)]
    previews = ["".join(part if isinstance(part, str) else part.preview for part in plan) for plan in plans]
    removed_steps = False
    if len("\n\n".join(previews)) > HOOK_CONTEXT_CHARS:
        index = next((i for i, (_, key) in enumerate(fields) if key == "ephemeralMessage"), len(fields))
        plans = [
            _collapse(text, session_id, generated, block=block)
            for text, block in zip(originals[:index], blocks[:index], strict=True)
        ]
        if index < len(fields):
            plans.append(_collapse("\n\n".join(originals[index:]), session_id, generated))
            for owner, key in fields[index + 1 :]:
                del owner[key]
            response["injectSteps"] = [step for step in response["injectSteps"] if step]
            removed_steps = index + 1 < len(fields)
            fields = fields[: index + 1]
    bounded = ["".join(part if isinstance(part, str) else part.deliver() for part in plan) for plan in plans]
    for (owner, key), value in zip(fields, bounded, strict=True):
        owner[key] = value
    return removed_steps or bounded != originals
