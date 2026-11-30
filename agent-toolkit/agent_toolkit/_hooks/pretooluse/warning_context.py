"""PreToolUseの警告一覧を一つのadditionalContextへ整形する。"""

from __future__ import annotations

import re
from collections.abc import Sequence
lazy import hashlib

from agent_toolkit._common import message_format as _message_format
from agent_toolkit._common.persisted_output_reference import CODEX_NOTICE_REFERENCE_PREFIX
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._hooks import notice, output_budget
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


def bounded_codex_context(
    context: str, *, session_id: str, reserved_bytes: int = 0, agent_id: str = "main", operation_denied: bool = False
) -> str:
    encoded = context.encode("utf-8")
    limit = CODEX_CONTEXT_BYTES - reserved_bytes
    if len(encoded) <= limit:
        return context
    read_manual = "agent-toolkit:run-commands/references/managed-temp.md"
    retry = (
        "元の操作の未適用を確認できた場合だけ再試行してください。"
        if operation_denied
        else "元の操作は再発行せず、通知だけを回復してください。"
    )
    with notice.notice_cycle(session_id, "codex-pretooluse-context", agent_id):
        format_notice = notice.formatter("pretooluse")

        def unavailable(cause: str, check: str) -> str:
            return format_notice(
                f"{cause} 詳細は未配送。",
                tag="warn",
                removable_cause=False,
                fix=f"`{read_manual}` を読み、{check}を確認してください。{retry}",
            )

        if not session_id:
            return unavailable("会話IDが無いため保存できなかった。", "hook入力の会話ID")

        try:
            directory = managed_temp.resolve_session_temp(session_id)
            path = directory / f"codex-pretooluse-notices-{hashlib.sha256(encoded).hexdigest()}.md"
            body = f"{CODEX_NOTICE_REFERENCE_PREFIX}{path}"
            fix = "保存した通知を取得し、必要な対処を行ってください。"
            if len(llm_notice(f"{body}\n{fix}", "pretooluse", tag="warn").encode("utf-8")) > limit:
                return unavailable("保存先のパスが通知枠を超えた。", "短いパスに収まる配置")
            reference = format_notice(body, tag="warn", removable_cause=False, fix=fix)
            if not reference:
                return ""
            output_budget.save_if_missing(path, context, atomic_write)
        except (OSError, ValueError, managed_temp.ManagedTempError) as error:
            return unavailable(f"通知の一時保存に失敗した（{type(error).__name__}）。", "保存先の権限と空き容量")
        notice.transfer_delivery(context, reference)
        return reference
