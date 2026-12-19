from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
lazy import hashlib
lazy from collections.abc import Callable, Sequence

from agent_toolkit._common import message_format
from agent_toolkit._common.message_format import GeneratedMessage
from agent_toolkit._hooks import notice
from agent_toolkit._hooks.message_format import llm_notice
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._hooks import notice_render, notice_text

if TYPE_CHECKING:
    from pathlib import Path

NOTICE_BODY_CHARS = 3_000
HOOK_CONTEXT_CHARS = 6_000
_REFERENCE_CHARS = 1_000
_BLOCK_INLINE_LIMIT = 1_000
_ELEMENT_RE = re.compile(
    rf'(?ms)^<{message_format.AUTO_INSERTED_ELEMENT} source="(?P<source>[^"]*)" kind="(?P<kind>[^"]*)"[^>]*>\n'
    rf"(?P<body>.*?)\n</{message_format.AUTO_INSERTED_ELEMENT}>$"
)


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


def _notice_excerpt(item: GeneratedMessage, body: str) -> str:
    """先頭の行と次の操作の行（生成元が組み立てた通知は最後の行）を、中央を省いて残す。  pyfltr: allow-comment"""
    lines = body.strip().splitlines() or [""]
    kept = [_middle_elided(lines[0], _BLOCK_INLINE_LIMIT // 3)]
    next_action = next((line for line in reversed(lines[1:]) if line.startswith("次の操作: ")), None)
    if next_action is None and item.lead and len(lines) > 1:
        next_action = lines[-1]
    if next_action:
        kept.append(_middle_elided(next_action, _BLOCK_INLINE_LIMIT // 3))
    return llm_notice("\n…\n".join(kept), item.source, tag=item.kind)


def _lead_and_details(item: GeneratedMessage) -> tuple[str, str]:
    """通知を、欄に残す本文・次の操作と、退避してよい詳細へ分ける。

    生成元が詳細を分けた通知はその境界を使う。分けていない通知は、先頭の行（検出した事実と求める操作）と
    最後の`次の操作:`以降の行を本文とし、間の行を詳細とみなす。 pyfltr: allow-comment
    """
    if item.lead:
        return item.lead, item.details
    lines = item.body.strip().splitlines()
    index = next((i for i in range(len(lines) - 1, 0, -1) if lines[i].startswith("次の操作: ")), len(lines))
    return "\n".join(lines[:1] + lines[index:]), "\n".join(lines[1:index]).strip()


_SegmentState = Literal["keep", "split", "excerpt", "moved"]


@dataclass
class _Segment:
    text: str
    item: GeneratedMessage | None = None
    state: _SegmentState = "keep"
    lead: str = ""
    saved: str = ""

    def inline(self) -> str:
        return self.text if self.state == "keep" else self.lead

    def excerpt(self) -> None:
        """本文と次の操作を中央省略で残し、全文を退避する。  pyfltr: allow-comment"""
        if self.item is not None and self.state in {"keep", "split"}:
            lead, _ = _lead_and_details(self.item)
            self.state, self.lead, self.saved = "excerpt", _notice_excerpt(self.item, lead), self.text

    def split(self, cap: int, size: Callable[[str], int]) -> bool:
        """詳細だけを退避へ回す。本文と次の操作が上限を超えるときは抜粋を残し、全文を退避する。  pyfltr: allow-comment"""
        if self.state != "keep":
            return False
        if self.item is None:
            if not self.text.strip():
                return False
            self.state, self.saved = "moved", self.text.strip()
            return True
        lead, details = _lead_and_details(self.item)
        if not details:
            if size(self.item.body) <= cap:
                return False
            self.state, self.lead, self.saved = "excerpt", _notice_excerpt(self.item, lead), self.text
            return True
        if size(lead) > cap:
            self.state, self.lead, self.saved = "excerpt", _notice_excerpt(self.item, lead), self.text
            return True
        kind = self.item.kind
        self.state = "split"
        self.lead = llm_notice(lead, self.item.source, tag=kind)
        self.saved = message_format.xml_message(
            message_format.AUTO_INSERTED_ELEMENT, details, {"source": self.item.source, "kind": kind}
        )
        return True


def _outer_notices(text: str, generated: Sequence[GeneratedMessage]) -> list[GeneratedMessage]:
    present = [item for item in dict.fromkeys(generated) if item.text and item.text in text]
    if not generated:
        present = [
            GeneratedMessage(match[0], match["source"], match["kind"], match["body"]) for match in _ELEMENT_RE.finditer(text)
        ]
    return [item for item in present if not any(other.text != item.text and item.text in other.text for other in present)]


def _segments(text: str, generated: Sequence[GeneratedMessage]) -> list[_Segment]:
    notices = _outer_notices(text, generated)
    segments: list[_Segment] = []
    position = 0
    while found := [(index, item) for item in notices if (index := text.find(item.text, position)) >= 0]:
        index, item = min(found, key=lambda pair: (pair[0], -len(pair[1].text)))
        if index > position:
            segments.append(_Segment(text[position:index]))
        segments.append(_Segment(item.text, item))
        position = index + len(item.text)
    if position < len(text):
        segments.append(_Segment(text[position:]))
    return segments


class _Field:
    """警告・通知の欄。各通知の本文と次の操作を欄に残し、詳細と生成元の外の本文だけを退避する。  pyfltr: allow-comment"""

    def __init__(self, text: str, generated: Sequence[GeneratedMessage], reference: Callable[[str], str]) -> None:
        self.text = text
        self.segments = _segments(text, generated)
        self.reference = reference

    def saved(self) -> str:
        return "\n\n".join(segment.saved for segment in self.segments if segment.state != "keep")

    def inline(self) -> str:
        if all(segment.state == "keep" for segment in self.segments):
            return self.text
        return re.sub(r"\n{3,}", "\n\n", "".join(segment.inline() for segment in self.segments)).strip()

    def preview(self) -> str:
        saved = self.saved()
        return "\n\n".join(filter(None, (self.inline(), self.reference(saved) if saved else "")))

    def notices(self) -> list[_Segment]:
        return [segment for segment in self.segments if segment.item is not None]

    def untracked(self) -> list[_Segment]:
        return [segment for segment in self.segments if segment.item is None]


def _shrink(fields: Sequence[_Field], fits: Callable[[], bool], size: Callable[[str], int], cap: int) -> None:
    """収まるまで、長い通知の詳細、生成元の外の本文、短い通知の詳細の順に退避する。

    それでも収まらないときは長い通知を大きい順に中央省略へ、次に全文の退避へ回し、短い通知を残す。 pyfltr: allow-comment
    """
    notices = sorted((s for field in fields for s in field.notices()), key=lambda s: size(s.text), reverse=True)
    steps = [
        *(s for s in notices if size(s.text) > _BLOCK_INLINE_LIMIT),
        *(s for field in fields for s in field.untracked()),
        *(s for s in notices if size(s.text) <= _BLOCK_INLINE_LIMIT),
    ]
    for segment in steps:
        if fits():
            return
        segment.split(cap, size)
    for segment in notices:
        if fits():
            return
        if size(segment.text) > _BLOCK_INLINE_LIMIT:
            segment.excerpt()
    for segment in notices:
        if fits():
            return
        segment.state, segment.lead, segment.saved = "moved", "", segment.text


class CodexField(_Field):
    """CodexのPreToolUseの文脈。退避先の案内は呼び出し側が付けるため、欄の大きさは残す本文だけで測る。  pyfltr: allow-comment"""

    def __init__(self, text: str, generated: Sequence[GeneratedMessage]) -> None:
        super().__init__(text, generated, lambda _saved: "")


def shrink_codex(field: CodexField, limit: int) -> None:
    _shrink([field], lambda: _encoded_size(field.inline()) <= limit, _encoded_size, limit)


class _ClaudeField(_Field):
    def __init__(self, text: str, session_id: str, generated: Sequence[GeneratedMessage]) -> None:
        self.session_id = session_id
        self._references: dict[str, str | _Reference] = {}
        super().__init__(text, generated, lambda saved: self._preview_of(self._reference_for(saved)))

    @staticmethod
    def _preview_of(reference: str | _Reference) -> str:
        return reference if isinstance(reference, str) else reference.preview

    def _reference_for(self, saved: str) -> str | _Reference:
        if saved not in self._references:
            self._references[saved] = _reference(saved, self.session_id)
        return self._references[saved]

    def deliver(self) -> str:
        saved = self.saved()
        if not saved:
            return self.text
        reference = self._reference_for(saved)
        delivered = reference if isinstance(reference, str) else reference.deliver()
        if isinstance(reference, _Reference) and delivered == reference.preview:
            for segment in self.segments:
                if segment.state == "split":
                    notice.transfer_delivery(segment.text, segment.lead)
        return "\n\n".join(filter(None, (self.inline(), delivered)))


@dataclass(frozen=True)
class _Fixed:
    parts: list[str | _Reference]

    def preview(self) -> str:
        return "".join(part if isinstance(part, str) else part.preview for part in self.parts)

    def deliver(self) -> str:
        return "".join(part if isinstance(part, str) else part.deliver() for part in self.parts)


def _collapse_block(text: str, session_id: str, generated: Sequence[GeneratedMessage]) -> _Fixed:
    inline, details = split_block(text, generated)
    parts: list[str | _Reference] = [inline, "\n\n"] if inline and details else [inline] if inline else []
    if details:
        parts.append(_reference(details, session_id))
    return _Fixed(parts)


def _bound_field(text: str, session_id: str, generated: Sequence[GeneratedMessage], *, block: bool) -> _Fixed | _ClaudeField:
    if len(text) <= NOTICE_BODY_CHARS:
        return _Fixed([text])
    field = _ClaudeField(text, session_id, generated)
    for segment in field.notices():
        if segment.item is not None and len(segment.item.body) > NOTICE_BODY_CHARS:
            if block and segment.item.kind == "block":
                return _collapse_block(text, session_id, generated)
            segment.split(NOTICE_BODY_CHARS, len)
    if sum(len(segment.text.strip()) for segment in field.untracked()) > NOTICE_BODY_CHARS:
        if block:
            return _collapse_block(text, session_id, generated)
        for segment in field.untracked():
            segment.split(NOTICE_BODY_CHARS, len)
    return field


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
    specific = response.get("hookSpecificOutput")
    event = specific.get("hookEventName") if isinstance(specific, dict) else None
    # この時の`reason`は通知でなく、秘匿値を伏せたツール結果の全文なので、通知の上限で切らない。  # pyfltr: allow-comment
    replaced_result = event == "PostToolUse" and response.get("decision") == "block"
    fields = [item for item in notice.model_context_fields(response) if not (replaced_result and item[1] == "reason")]
    originals = [owner[key] for owner, key in fields]
    blocks = [_is_block(response, owner, key) for owner, key in fields]
    plans = [_bound_field(text, session_id, generated, block=block) for text, block in zip(originals, blocks, strict=True)]
    removed_steps = False

    def fits() -> bool:
        return len("\n\n".join(plan.preview() for plan in plans)) <= HOOK_CONTEXT_CHARS

    if not fits():
        index = next((i for i, (_, key) in enumerate(fields) if key == "ephemeralMessage"), len(fields))
        texts = originals[:index]
        if index < len(fields):
            texts.append("\n\n".join(originals[index:]))
            for owner, key in fields[index + 1 :]:
                del owner[key]
            response["injectSteps"] = [step for step in response["injectSteps"] if step]
            removed_steps = index + 1 < len(fields)
            fields = fields[: index + 1]
        plans = [
            _collapse_block(text, session_id, generated)
            if i < index and blocks[i]
            else _ClaudeField(text, session_id, generated)
            for i, text in enumerate(texts)
        ]
        _shrink([plan for plan in plans if isinstance(plan, _ClaudeField)], fits, len, NOTICE_BODY_CHARS)
    bounded = [plan.deliver() for plan in plans]
    for (owner, key), value in zip(fields, bounded, strict=True):
        owner[key] = value
    return removed_steps or bounded != originals
