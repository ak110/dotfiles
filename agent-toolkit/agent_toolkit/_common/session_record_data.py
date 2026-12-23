from __future__ import annotations

import datetime
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal, NamedTuple

from agent_toolkit._common.agy_records import is_agy_entry, normalize_entries
from agent_toolkit._common.json_lines import split_joined_line

_Runtime = Literal["claude", "codex", "agy", "opencode"]


class _Record(NamedTuple):
    line: int
    text: str
    entry: dict[str, Any]

    @property
    def raw_entry(self) -> dict[str, Any]:
        return json.loads(self.text)


class _RecordRecovery(NamedTuple):
    line: int
    superseded_by: int | None
    ordinal: int | None
    entry_type: str | None
    length: int
    method: Literal["superseded", "zero-filled-skipped", "joined-fragment-superseded", "joined-fragment-lost"] = "superseded"


class _RecordLoadFailure(NamedTuple):
    reason: str
    line: int | None = None


class _RecordLoad(NamedTuple):
    records: list[_Record] | None
    recoveries: tuple[_RecordRecovery, ...] = ()
    failure: _RecordLoadFailure | None = None
    gaps: tuple[_RecordLoadFailure, ...] = ()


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
    if any(entry.get("type") == "agent_toolkit_input" or isinstance(entry.get("sessionID"), str) for entry in entries):
        return "opencode"
    if any(is_agy_entry(entry) for entry in entries):
        return "agy"
    entry_types = {entry.get("type") for entry in entries}
    if entry_types & {"response_item", "event_msg"}:
        return "codex"
    if entry_types & {"user", "assistant", "interrupt", "attachment", "queue-operation"} or any(
        entry.get("isSidechain") is True or "toolUseResult" in entry for entry in entries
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


_PARTIAL_HEAD = re.compile(rb'^\{"timestamp":"[^"]*","ordinal":(\d+),"type":"([^"]+)",')


def _superseding_line(broken: bytes, following: list[tuple[int, bytes]]) -> _RecordRecovery | None:
    """成立しない行が、直後の完全な行の途中までの書き込みであれば対応を返す。 pyfltr: allow-comment

    Codexのrolloutでは、途中で終わった行（JSONの文字列やUTF-8の多バイト文字の途中で終わった行）の直後に、
    同じ`ordinal`の完全な行が書かれた記録を観測した。
    同じ`ordinal`と`type`を持ち、`payload`以降のバイト列が直後の行の接頭辞である場合に限って置き換え、
    それ以外の破損は回復せず読込失敗として扱う。
    """
    head = _PARTIAL_HEAD.match(broken)
    marker = broken.find(b'"payload":')
    if head is None or marker < 0:
        return None
    ordinal, entry_type, body = int(head.group(1)), head.group(2), broken[marker:]
    for number, line in following:
        if not line.strip():
            continue
        candidate = _PARTIAL_HEAD.match(line)
        start = line.find(b'"payload":')
        if candidate is None or int(candidate.group(1)) != ordinal or candidate.group(2) != entry_type:
            return None
        if start < 0 or not line[start:].startswith(body):
            return None
        try:
            json.loads(line.decode("utf-8"))
        except ValueError:
            return None
        return _RecordRecovery(0, number, ordinal, entry_type.decode("utf-8", "replace"), len(broken))
    return None


def _skipped_zero_filled_lines(
    broken: tuple[int, bytes], lines: Iterator[tuple[int, bytes]], previous_ordinal: int | None
) -> tuple[list[_RecordRecovery], tuple[int, bytes]] | None:
    """NULで始まる成立しない行の連続が、`ordinal`の欠けない記録の間にある場合だけ解析対象から除く。 pyfltr: allow-comment

    OSの異常終了後のCodexのrolloutで、NULの並びに続いて断片だけが残る行を観測した。
    直前の完全な行と直後の完全な行の`ordinal`が連続していれば記録の欠落はないため、
    間にある行を解析対象から除き、直後の完全な行の番号を`superseded_by`に記録する。
    それ以外は記録の欠落を否定できないため、読込失敗として扱う。
    """
    if previous_ordinal is None or not broken[1].startswith(b"\0"):
        return None
    skipped = [broken]
    for number, value in lines:
        value = value.removesuffix(b"\n").removesuffix(b"\r")
        if not value.strip():
            continue
        if value.startswith(b"\0"):
            skipped.append((number, value))
            continue
        head = _PARTIAL_HEAD.match(value)
        if head is None or int(head.group(1)) != previous_ordinal + 1:
            return None
        try:
            json.loads(value.decode("utf-8"))
        except ValueError:
            return None
        entry_type = head.group(2).decode("utf-8", "replace")
        recoveries = [
            _RecordRecovery(line, number, previous_ordinal + 1, entry_type, len(raw), "zero-filled-skipped")
            for line, raw in skipped
        ]
        return recoveries, (number, value)
    return None


class _RecordReadError(ValueError):
    def __init__(self, failure: _RecordLoadFailure) -> None:
        super().__init__(failure.reason)
        self.failure = failure


def _joined_fragment_recovery(path: Path, number: int, fragment: bytes) -> _RecordRecovery:
    with path.open("rb") as stream:
        for other, value in enumerate(stream, start=1):
            if other == number or not value.startswith(fragment):
                continue
            try:
                complete = json.loads(value.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8"))
            except ValueError:
                continue
            if isinstance(complete, dict):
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


def _iter_record_lines(raw_path: str | None, recoveries: list[_RecordRecovery]) -> Iterator[_Record]:
    """JSONLをLF単位で読み、記録の欠落がないか欠落を診断へ残せる破損だけを回復する。 pyfltr: allow-comment

    回復は記録の書式ごとに条件を足すのではなく、欠落の有無を同じファイル内の証拠で確かめられるか、
    失われた範囲を回復の記録（`recoveries`）へ残して後続の記録を失わない場合に限る。
    現在の回復は、部分書き込みの直後の完全行による置換、欠落のないNUL始まりの行の除外、
    途切れた断片と完全な記録が連結された行からの断片の除外である。
    それ以外の破損は欠落を否定できないため受理せず、呼出側がそれまでの結果を破棄してファイル全体を不成立にする。
    バイナリ反復を使い、JSON文字列内のU+2028を行区切りとしない。
    """
    if not raw_path:
        raise _RecordReadError(_RecordLoadFailure("記録のパスが指定されていない"))
    path = Path(raw_path)
    if not path.is_absolute():
        raise _RecordReadError(_RecordLoadFailure(f"記録のパスが絶対パスでない: {raw_path}"))
    try:
        with path.open("rb") as stream:
            lines = enumerate(stream, start=1)
            previous_ordinal: int | None = None
            for number, raw in lines:
                raw = raw.removesuffix(b"\n").removesuffix(b"\r")
                if not raw.strip():
                    continue
                try:
                    line = raw.decode("utf-8")
                    parsed = json.loads(line)
                except ValueError as error:
                    zero_filled = _skipped_zero_filled_lines((number, raw), lines, previous_ordinal)
                    if zero_filled is not None:
                        skipped, (number, raw) = zero_filled
                        recoveries.extend(skipped)
                    elif raw.startswith(b"\0"):
                        raise _RecordReadError(_RecordLoadFailure(f"{number}行目を読めない: {error}", number)) from error
                    elif _PARTIAL_HEAD.match(raw) is None and (joined := split_joined_line(raw)) is not None:
                        # Codexの部分書き込みは置換で扱い、それ以外の連結行では後半を保つ。 pyfltr: allow-comment
                        start = joined[0]
                        recoveries.append(_joined_fragment_recovery(path, number, raw[:start]))
                        raw = raw[start:]
                    else:
                        following = next(
                            ((n, value.removesuffix(b"\n").removesuffix(b"\r")) for n, value in lines if value.strip()),
                            None,
                        )
                        recovery = _superseding_line(raw, [following] if following is not None else [])
                        if recovery is None:
                            raise _RecordReadError(_RecordLoadFailure(f"{number}行目を読めない: {error}", number)) from error
                        recoveries.append(recovery._replace(line=number))
                        assert following is not None
                        number, raw = following
                        del following
                    line = raw.decode("utf-8")
                    parsed = json.loads(line)
                ordinal = parsed.get("ordinal") if isinstance(parsed, dict) else None
                previous_ordinal = ordinal if isinstance(ordinal, int) else None
                if isinstance(parsed, dict):
                    yield _Record(number, line, _analysis_entry(parsed))
    except OSError as error:
        raise _RecordReadError(_RecordLoadFailure(f"記録を読み取れない: {error}")) from error


def _load_records_checked(raw_path: str | None, *, allow_partial_records: bool = False) -> _RecordLoad:
    # 部分取得でも正常な全行を解析するため、先に厳密な読み取りを重ねない。  pyfltr: allow-comment
    if allow_partial_records and raw_path and Path(raw_path).is_absolute():
        return _partial_record_load(Path(raw_path))
    recoveries: list[_RecordRecovery] = []
    try:
        records = list(_iter_record_lines(raw_path, recoveries))
    except _RecordReadError as error:
        return _RecordLoad(None, failure=error.failure)
    records = _without_kept_copies(records)
    normalized = normalize_entries([record.entry for record in records])
    return _RecordLoad(_with_entries(records, normalized), tuple(recoveries))


def _without_kept_copies(records: list[_Record]) -> list[_Record]:
    """Claude Codeが圧縮で残した行を境界の後へ書き直した分を除く。  pyfltr: allow-comment

    書き直した行は`uuid`だけが新しく、種類と時刻は元の行と同じである。
    残すと、同じ依頼が2回あったと数え、処理した依頼を未応答と示す。
    """
    before: set[tuple[Any, Any]] = set()
    pending: list[tuple[Any, Any]] = []
    kept = []
    for record in records:
        entry = record.entry
        if entry.get("type") == "system" and entry.get("subtype") == "compact_boundary":
            before.update(pending)
            pending = []
        elif entry.get("type") in {"user", "assistant", "attachment"} and (at := entry.get("timestamp")):
            key = (entry["type"], at)
            if key in before:
                continue
            pending.append(key)
        kept.append(record)
    return kept


def _with_entries(records: list[_Record], entries: list[dict[str, Any]]) -> list[_Record]:
    return [
        record if entry is record.entry else record._replace(entry=entry)
        for record, entry in zip(records, entries, strict=True)
    ]


def _partial_record_load(path: Path) -> _RecordLoad:
    try:
        with path.open("rb") as stream:
            lines = [(number, raw.removesuffix(b"\n").removesuffix(b"\r")) for number, raw in enumerate(stream, 1)]
    except OSError as error:
        return _RecordLoad(None, failure=_RecordLoadFailure(f"記録を読み取れない: {error}"))
    records = []
    recoveries = []
    gaps = []
    skipped: set[int] = set()
    previous_ordinal = None
    for index, (number, raw) in enumerate(lines):
        if number in skipped or not raw.strip():
            continue
        try:
            text = raw.decode("utf-8")
            entry = json.loads(text)
            if not isinstance(entry, dict):
                raise ValueError("JSON objectではない")
        except ValueError as error:
            following = next(((n, value) for n, value in lines[index + 1 :] if value.strip()), None)
            replacement = _superseding_line(raw, [following] if following else [])
            zero = _skipped_zero_filled_lines((number, raw), iter(lines[index + 1 :]), previous_ordinal)
            if zero is not None:
                recovered, _ = zero
                recoveries.extend(recovered)
                skipped.update(item.line for item in recovered)
                continue
            if replacement is not None:
                recoveries.append(replacement._replace(line=number))
                continue
            joined = split_joined_line(raw) if _PARTIAL_HEAD.match(raw) is None else None
            if joined is None:
                gaps.append(_RecordLoadFailure(str(error), number))
                continue
            start = joined[0]
            recoveries.append(_joined_fragment_recovery(path, number, raw[:start]))
            text = raw[start:].decode("utf-8")
            entry = json.loads(text)
        ordinal = entry.get("ordinal")
        previous_ordinal = ordinal if isinstance(ordinal, int) else None
        records.append(_Record(number, text, _analysis_entry(entry)))
    records = _without_kept_copies(records)
    records = _with_entries(records, normalize_entries([record.entry for record in records]))
    return _RecordLoad(_mark_record_gaps(records, gaps), tuple(recoveries), gaps=tuple(gaps))


def _mark_record_gaps(records: list[_Record], gaps: list[_RecordLoadFailure]) -> list[_Record]:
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
