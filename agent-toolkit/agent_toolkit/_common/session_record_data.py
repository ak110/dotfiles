from __future__ import annotations

import datetime
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal, NamedTuple

from agent_toolkit._common import record_rows
from agent_toolkit._common.agy_records import is_agy_entry, normalize_entries

_Runtime = Literal["claude", "codex", "agy", "opencode"]


class _Record(NamedTuple):
    line: int
    text: str
    entry: dict[str, Any]

    @property
    def raw_entry(self) -> dict[str, Any]:
        return record_rows.decode_row(self.text.encode()) or {}


class _RecordRecovery(NamedTuple):
    line: int
    superseded_by: int | None
    ordinal: int | None
    entry_type: str | None
    length: int
    method: str = "superseded"


class _RecordLoadFailure(NamedTuple):
    reason: str
    line: int | None = None


class _RecordLoad(NamedTuple):
    records: list[_Record] | None
    recoveries: tuple[_RecordRecovery, ...] = ()
    failure: _RecordLoadFailure | None = None
    gaps: tuple[_RecordLoadFailure, ...] = ()

    @property
    def broken_lines(self) -> int:
        return len(self.gaps) + sum(item.method == "joined-fragment-lost" for item in self.recoveries)


def _text_blocks(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]


def _json_object(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError, ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _detect_runtime(entries: list[dict[str, Any]]) -> _Runtime | None:
    if any(
        (entry.get("type") == "agent_toolkit_input" and entry.get("engine") != "agy") or isinstance(entry.get("sessionID"), str)
        for entry in entries
    ):
        return "opencode"
    if any(is_agy_entry(entry) for entry in entries):
        return "agy"
    if any(record_rows.is_codex_item(entry) or record_rows.is_codex_event(entry) for entry in entries):
        return "codex"
    entry_types = {entry.get("type") for entry in entries}
    if entry_types & {"user", "assistant", "interrupt", "attachment", "queue-operation"} or any(
        record_rows.is_sidechain(entry) or "toolUseResult" in entry for entry in entries
    ):
        return "claude"
    return None


def _analysis_entry(entry: dict[str, Any]) -> dict[str, Any]:
    if entry.get("type") not in {"user", "assistant"} and "message" in entry:
        entry = {key: value for key, value in entry.items() if key != "message"}
    payload = entry.get("payload")
    if isinstance(payload, dict) and "type" in payload and not isinstance(payload["type"], str):
        entry = {**entry, "payload": {key: value for key, value in payload.items() if key != "type"}}
    return entry


_RECOVERY_METHODS = {"superseded": "superseded", "zero-filled": "zero-filled-skipped"}


class _RecordReadError(ValueError):
    def __init__(self, failure: _RecordLoadFailure) -> None:
        super().__init__(failure.reason)
        self.failure = failure


def _joined_fragment_recovery(path: Path, number: int, fragment: bytes) -> _RecordRecovery:
    with path.open("rb") as stream:
        for other, value in enumerate(stream, start=1):
            if other == number or not value.startswith(fragment):
                continue
            if (complete := record_rows.decode_row(value)) is not None:
                entry_type = complete.get("type")
                return _RecordRecovery(
                    number,
                    other,
                    None,
                    entry_type if isinstance(entry_type, str) else None,
                    len(fragment),
                    "joined-fragment-superseded",
                )
    return _RecordRecovery(number, None, None, None, len(fragment), "joined-fragment-lost")


def _recoveries(path: Path, skipped: list[record_rows.Skipped]) -> tuple[_RecordRecovery, ...]:
    return tuple(
        _joined_fragment_recovery(path, item.number, item.raw)
        if item.reason == "joined"
        else _RecordRecovery(
            item.number, item.replaced_by, item.ordinal, item.entry_type, len(item.raw), _RECOVERY_METHODS[item.reason]
        )
        for item in skipped
        if item.reason != "unreadable"
    )


def _gaps(skipped: list[record_rows.Skipped]) -> tuple[_RecordLoadFailure, ...]:
    return tuple(
        _RecordLoadFailure(f"{item.number}行目を読めない", item.number) for item in skipped if item.reason == "unreadable"
    )


def _iter_records(
    path: Path, skipped: list[record_rows.Skipped], *, history: record_rows.RowHistory | None = None
) -> Iterator[_Record]:
    try:
        with path.open("rb") as stream:
            for row in record_rows.rows(stream, history=history, skipped=skipped):
                yield _Record(row.number, row.raw.decode("utf-8", "replace"), _analysis_entry(row.entry))
    except OSError as error:
        raise _RecordReadError(_RecordLoadFailure(f"記録を読み取れない: {error}")) from error


def _load_records_checked(raw_path: str | None) -> _RecordLoad:
    if not raw_path:
        return _RecordLoad(None, failure=_RecordLoadFailure("記録のパスが指定されていない"))
    path = Path(raw_path)
    if not path.is_absolute():
        return _RecordLoad(None, failure=_RecordLoadFailure(f"記録のパスが絶対パスでない: {raw_path}"))
    skipped: list[record_rows.Skipped] = []
    try:
        records = list(_iter_records(path, skipped, history=record_rows.RowHistory()))
    except _RecordReadError as error:
        return _RecordLoad(None, failure=error.failure)
    records = _with_entries(records, normalize_entries([record.entry for record in records]))
    gaps = _gaps(skipped)
    if gaps and not records:
        return _RecordLoad(None, failure=gaps[0])
    return _RecordLoad(_mark_record_gaps(records, gaps) if gaps else records, _recoveries(path, skipped), gaps=gaps)


def _with_entries(records: list[_Record], entries: list[dict[str, Any]]) -> list[_Record]:
    return [
        record if entry is record.entry else record._replace(entry=entry)
        for record, entry in zip(records, entries, strict=True)
    ]


def _mark_record_gaps(records: list[_Record], gaps: tuple[_RecordLoadFailure, ...]) -> list[_Record]:
    previous = 0
    marked = []
    for record in records:
        crossed = any(gap.line is not None and previous < gap.line < record.line for gap in gaps)
        marked.append(record._replace(entry={**record.entry, "_record_gap_before": True}) if crossed else record)
        previous = record.line
    return marked


def _load_records(raw_path: str | None) -> list[_Record] | None:
    return _load_records_checked(raw_path).records


def _parse_timestamp(value: str) -> datetime.datetime:
    parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.UTC)


def _record_timestamp(record: _Record) -> datetime.datetime | None:
    return _timestamp_value(record.entry.get("timestamp"))


def _timestamp_value(value: object) -> datetime.datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.datetime.fromtimestamp(value / 1000, datetime.UTC)
    if not isinstance(value, str):
        return None
    try:
        return _parse_timestamp(value)
    except ValueError:
        return None
