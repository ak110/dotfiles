"""オーケストレーター自身の判断の記録。スーパーバイザーの状態とは別に保存する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import time
from typing import Any, TypedDict, TypeGuard

from agent_toolkit._atk.loop import state_file
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check

TEXT_LIMIT = 300
DIRECTIVE_LIMIT = 10


class Directive(TypedDict):
    id: str
    text: str
    at: float


class LaneReason(TypedDict):
    text: str
    at: float
    lanes: list[str]


class Judgment(TypedDict, total=False):
    lane_reason: LaneReason
    directives: list[Directive]
    directive_seq: Any


def read_judgment(path: pathlib.Path) -> Judgment | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError, ValueError:
        return None
    if not isinstance(value, dict):
        return None
    value.pop("action", None)
    return value if _valid(value) else None


def _valid(value: dict[str, Any]) -> TypeGuard[Judgment]:
    if "lane_reason" in value:
        item = value["lane_reason"]
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            return False
        timestamp = item.get("at")
        if type(timestamp) not in (int, float) or not 0 <= timestamp <= 8.64e12:
            return False
        if not isinstance(item.get("lanes"), list) or any(not isinstance(lane, str) for lane in item["lanes"]):
            return False
    directives = value.get("directives", [])
    return isinstance(directives, list) and not any(
        not isinstance(row, dict)
        or not isinstance(row.get("id"), str)
        or not isinstance(row.get("text"), str)
        or type(row.get("at")) not in (int, float)
        for row in directives
    )


def lane_wis() -> dict[str, frozenset[str]] | None:
    from agent_toolkit._atk import lane_records  # noqa: PLC0415

    try:
        registrations = lane_records.list_resources()
        if registrations["errors"]:
            return None
        return {
            f"{row['record_path']}:{row['record'].get('created_at', '')}": frozenset(
                map(str, lane_records.allocation(dict(row["record"]))["lane_wis"])
            )
            for row in registrations["records"]
            if row["record"].get("ready") is True and not lane_records.allocation(dict(row["record"]))["integrated"]
        }
    except OSError, ValueError, AttributeError:
        return None


def lanes() -> frozenset[str] | None:
    wis = lane_wis()
    return None if wis is None else frozenset(wis)


def require_current(directory: pathlib.Path, session_id: str | None) -> None:
    if state_file.current(directory, session_id) is None:
        raise ValueError(Check.OWNER.explain("判断の記録は現在のオーケストレーターのセッションから行う"))


def _current_record(directory: pathlib.Path, session_id: str | None) -> Judgment:
    require_current(directory, session_id)
    record = read_judgment(directory / "judgment.json")
    if record is None:
        raise ValueError("現在の判断記録を読み取れない")
    return record


def _check_length(text: str) -> None:
    if len(text) > TEXT_LIMIT:
        raise ValueError(Check.MISTAKE.explain(f"判断の本文は{TEXT_LIMIT}文字以内で指定する"))


def directives(directory: pathlib.Path) -> list[Directive] | None:
    """後任へ渡す、交代の後も有効なオーケストレーターの判断を記録順に返す。読めなければNone。  pyfltr: allow-comment"""
    record = read_judgment(directory / "judgment.json")
    return None if record is None else list(record.get("directives", []))


def add_directive(directory: pathlib.Path, session_id: str | None, text: str) -> str:
    """交代の後も有効な判断を記録し、取り消しに使うIDを返す。  pyfltr: allow-comment

    交代の理由によらず後任が読めるよう、スーパーバイザーが後任の作業契約へ載せる。件数の上限で契約の肥大化を防ぐ。
    pyfltr: allow-comment
    """
    record = _current_record(directory, session_id)
    _check_length(text)
    rows = list(record.get("directives", []))
    if len(rows) >= DIRECTIVE_LIMIT:
        raise ValueError(
            Check.MISTAKE.explain(
                f"判断は{DIRECTIVE_LIMIT}件までで、同じ事項の判断を改めるなら--replace <ID>で置き換え、"
                "当てはまらない判断は--clear --idで外してから記録する"
            )
        )
    sequence = int(record.get("directive_seq", 0)) + 1
    ident = f"dir-{sequence}"
    rows.append({"id": ident, "text": text, "at": time.time()})
    record["directives"] = rows
    record["directive_seq"] = sequence
    atomic_write(directory / "judgment.json", json.dumps(record, ensure_ascii=False))
    return ident


def replace_directive(directory: pathlib.Path, session_id: str | None, ident: str, text: str) -> tuple[str, str]:
    """記録中の判断identを新しい判断へ1回の書き込みで置き換え、新しいIDと置き換えた本文を返す。  pyfltr: allow-comment

    件数は変わらないため上限の検査を当てない。検査が1つでも失敗すれば書き込まず、元の記録を残す。
    pyfltr: allow-comment
    """
    record = _current_record(directory, session_id)
    _check_length(text)
    rows = list(record.get("directives", []))
    replaced = next((row for row in rows if row["id"] == ident), None)
    if replaced is None:
        raise ValueError(Check.MISTAKE.explain(f"記録中の判断に{ident}が無い"))
    sequence = int(record.get("directive_seq", 0)) + 1
    new_ident = f"dir-{sequence}"
    kept = [row for row in rows if row["id"] != ident]
    kept.append({"id": new_ident, "text": text, "at": time.time()})
    record["directives"] = kept
    record["directive_seq"] = sequence
    atomic_write(directory / "judgment.json", json.dumps(record, ensure_ascii=False))
    return new_ident, str(replaced.get("text", ""))


def release_directive(directory: pathlib.Path, session_id: str | None, ident: str) -> str:
    record = _current_record(directory, session_id)
    rows = list(record.get("directives", []))
    kept = [row for row in rows if row["id"] != ident]
    if len(kept) == len(rows):
        raise ValueError(Check.MISTAKE.explain(f"記録中の判断に{ident}が無い"))
    record["directives"] = kept
    atomic_write(directory / "judgment.json", json.dumps(record, ensure_ascii=False))
    return next(str(row.get("text", "")) for row in rows if row["id"] == ident)


def update_lane_reason(directory: pathlib.Path, session_id: str | None, text: str) -> None:
    record = _current_record(directory, session_id)
    path = directory / "judgment.json"
    if text:
        _check_length(text)
        current_lanes = lanes()
        if current_lanes is None:
            raise ValueError("現在のレーン登録を確かめられない")
        record["lane_reason"] = {"text": text, "at": time.time(), "lanes": sorted(current_lanes)}
    else:
        record.pop("lane_reason", None)
    atomic_write(path, json.dumps(record, ensure_ascii=False))
