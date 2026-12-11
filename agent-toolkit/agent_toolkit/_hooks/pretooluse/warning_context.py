"""PreToolUseの警告一覧を一つのadditionalContextへ整形する。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal
lazy import hashlib

from agent_toolkit._common import message_format as _message_format
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._hooks import notice, notice_render, output_budget
lazy from agent_toolkit._hooks.message_format import llm_notice

_COUNT_HEADER_RE = re.compile(r"\A警告: \d+件\n\n")
_NOTICE_PREFIX_RE = re.compile(rf'(?m)^<(?:{_message_format.AUTO_ELEMENT_NAME_PATTERN})\b[^>]*\bkind="warn"[^>]*>')
# Codexのデフォルト約2,500トークンに対し、byte単位まで分割される入力と標識の余裕を見込む。
# 通知全体のUTF-8バイト数で保守的に抑え、モデルごとのtokenizerへ依存しない。
CODEX_CONTEXT_BYTES = 2000
_CODEX_SPILL_RESERVE_BYTES = 600
CODEX_BLOCK_BYTES = CODEX_CONTEXT_BYTES - _CODEX_SPILL_RESERVE_BYTES


def format_warning_context(warnings: Sequence[str]) -> str:
    bodies = [_COUNT_HEADER_RE.sub("", warning, count=1) for warning in warnings if warning]
    if not bodies:
        return ""
    body = "\n\n".join(bodies)
    count = sum(max(1, len(_NOTICE_PREFIX_RE.findall(warning))) for warning in bodies)
    if count == 1:
        return body
    return f"警告: {count}件\n\n{body}"


def bounded_codex_context(  # noqa: PLR0913 -- 配送枠と通知の記録をキーワードで受け取る
    context: str,
    *,
    session_id: str,
    reserved_bytes: int = 0,
    agent_id: str = "main",
    operation_denied: bool = False,
    generated: Sequence[_message_format.GeneratedMessage] = (),
) -> str:
    """上限を超えた文脈から通知の詳細だけを退避し、各通知の本文と次の操作を欄に残す。  pyfltr: allow-comment"""
    encoded = context.encode("utf-8")
    limit = CODEX_CONTEXT_BYTES - reserved_bytes
    if len(encoded) <= limit:
        return context
    with notice.notice_cycle(session_id, "codex-pretooluse-context", agent_id):
        format_notice = notice.formatter("pretooluse")
        field = output_budget.CodexField(context, generated)

        def notice_bytes(item: notice.NoticeText) -> int:
            return len(llm_notice(f"{item.body}\n{item.fix}", "pretooluse", tag="warn").encode("utf-8"))

        def unavailable(problem: Literal["session", "path", "storage"], error_type: str = "") -> str:
            # 退避できないときも残り枠で本文と次の操作を残し、詳細を退避した通知は配送済みにしない。  pyfltr: allow-comment
            item = notice_render.codex_notice_unavailable(
                problem=problem, operation_denied=operation_denied, error_type=error_type
            )
            output_budget.shrink_codex(field, limit - notice_bytes(item) - 2)
            return "\n\n".join(filter(None, (field.inline(), format_notice(item, tag="warn", removable_cause=False))))

        if not session_id:
            return unavailable("session")

        try:
            directory = managed_temp.resolve_session_temp(session_id)
            probe = notice_render.codex_notice_reference(path=str(directory / f"codex-pretooluse-notices-{'0' * 64}.md"))
            reference_bytes = notice_bytes(probe)
            if reference_bytes > limit:
                return unavailable("path")
            output_budget.shrink_codex(field, limit - reference_bytes - 2)
            saved = field.saved()
            path = directory / f"codex-pretooluse-notices-{hashlib.sha256(saved.encode('utf-8')).hexdigest()}.md"
            reference = format_notice(notice_render.codex_notice_reference(path=str(path)), tag="warn", removable_cause=False)
            if reference:
                output_budget.save_if_missing(path, saved, atomic_write)
        except (OSError, ValueError, managed_temp.ManagedTempError) as error:
            return unavailable("storage", type(error).__name__)
        bounded = "\n\n".join(filter(None, (field.inline(), reference)))
        notice.transfer_delivery(context, bounded)
        return bounded
