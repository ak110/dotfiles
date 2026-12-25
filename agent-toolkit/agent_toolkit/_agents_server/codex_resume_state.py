"""保存済みCodex会話の再開拒否を分類し、不透明な状態の生成先を確かめる。

観測した記録形と架空fixtureの境界は`docs/development/audit-records-agents-server.md`の
「agent-toolkit/agent_toolkit/_agents_server/codex_resume_state.py：会話状態の生成先：2026年10月23日」にある。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_toolkit._common import record_rows, session_record_paths

INCOMPATIBLE_STATE = "threadStateIncompatible"
WRITER_CONFLICT = "threadWriterConflict"
WRITER_CONFLICT_NEXT_ACTION = (
    "新しいturnは始まっておらず、要求は未配送である。"
    "別のCodex実行プロセスが同じthreadを使用している可能性がある。"
    "所有側で対象threadの使用・購読を終え、解放を確認してから同じ`session_id`へ`atk agents send-message`を再送する。"
    "所有側の操作が分からない場合は、その操作を確認する必要がある"
)


class ThreadWriterConflictError(RuntimeError):
    pass


class IncompatibleResumeError(RuntimeError):
    pass


def _opaque(value: Any) -> bool:
    if isinstance(value, list):
        return any(_opaque(item) for item in value)
    if not isinstance(value, dict):
        return False
    return (
        value.get("type") == "compaction"
        or bool(value.get("compaction_response_id"))
        or bool(value.get("encrypted_content"))
        or any(_opaque(item) for item in value.values() if isinstance(item, dict | list))
    )


def validate_resume(
    session_id: str,
    target: str,
    confirmed_provider: str | None,
    record_path: str | None,
) -> None:
    if confirmed_provider == target:
        return
    paths = (Path(record_path),) if record_path else session_record_paths.find_codex_records(session_id)
    if len(paths) != 1:
        raise IncompatibleResumeError("Codexのセッション記録を一意に解決できず、再開先との状態互換性を確認できない")
    source = confirmed_provider
    metadata_found = False
    metadata_providers: set[str | None] = set()
    opaque = False
    try:
        skipped: list[record_rows.Skipped] = []
        with paths[0].open("rb") as stream:
            for row in record_rows.rows(stream, skipped=skipped):
                record = row.entry
                payload = record.get("payload")
                if record.get("type") == "session_meta" and isinstance(payload, dict):
                    if payload.get("id") != session_id:
                        raise ValueError("rollout session id does not match")
                    metadata_found = True
                    provider = payload.get("model_provider")
                    metadata_providers.add(provider if isinstance(provider, str) and provider else None)
                elif record.get("type") == "compacted" and isinstance(payload, dict):
                    history = payload.get("replacement_history")

                    opaque = _opaque(payload) if isinstance(history, list) else opaque or _opaque(payload)
                elif record_rows.is_codex_item(record):
                    opaque = opaque or _opaque(payload)
        if record_rows.lost(skipped):
            raise ValueError("rollout record has unreadable lines")
    except (OSError, ValueError) as error:
        raise IncompatibleResumeError("Codexのセッション記録を読めず、再開先との状態互換性を確認できない") from error
    if not metadata_found:
        raise IncompatibleResumeError("Codexのセッション記録に開始情報が無く、再開先との状態互換性を確認できない")
    if source is None and len(metadata_providers) == 1:
        source = next(iter(metadata_providers))
    if opaque and source != target:
        raise IncompatibleResumeError("Codexの会話に再開先との互換性を確認できない圧縮状態または暗号化状態がある")


def handoff_failure(status: str, error: Any) -> bool:
    if status != "failed" or not isinstance(error, dict):
        return False
    message = error.get("message")
    return error.get("codexErrorInfo") == INCOMPATIBLE_STATE or (
        isinstance(message, str)
        and (message.startswith("Codex App Server stopped:") or message.startswith("Codex connection rejected the request"))
    )
