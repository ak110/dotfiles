from __future__ import annotations

import json
import pathlib
import time
from typing import Any, TypedDict, TypeGuard

from agent_toolkit._atk.loop import state_file
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check


class LaneReason(TypedDict):
    text: str
    at: float
    lanes: list[str]


class Judgment(TypedDict, total=False):
    lane_reason: LaneReason


def read_judgment(path: pathlib.Path) -> Judgment | None:
    try:
        return _load(path)
    except OSError:
        return None


def _load(path: pathlib.Path) -> Judgment | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    for retired in ("action", "directives", "directive_seq"):
        value.pop(retired, None)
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
    return True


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


def lane_reason(directory: pathlib.Path) -> LaneReason | None:
    record = _load(directory / "judgment.json")
    if record is None:
        raise ValueError("段取りの記録が壊れている")
    return record.get("lane_reason")


def update_lane_reason(directory: pathlib.Path, session_id: str | None, text: str) -> None:
    record = _current_record(directory, session_id)
    path = directory / "judgment.json"
    if text:
        current_lanes = lanes()
        if current_lanes is None:
            raise ValueError("現在のレーン登録を確かめられない")
        record["lane_reason"] = {"text": text, "at": time.time(), "lanes": sorted(current_lanes)}
    else:
        record.pop("lane_reason", None)
    atomic_write(path, json.dumps(record, ensure_ascii=False))
