"""オーケストレーター自身の判断の記録。スーパーバイザーの状態とは別に保存する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import time
from typing import Any

from agent_toolkit._atk import lane_records
from agent_toolkit._common.atomic_file import atomic_write


def read_object(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def read_judgment(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError, ValueError:
        return None
    if not isinstance(value, dict):
        return None
    for field in ("lane_reason", "action"):
        if field not in value:
            continue
        item = value[field]
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            return None
        timestamp = item.get("at")
        if type(timestamp) not in (int, float) or not 0 <= timestamp <= 8.64e12:
            return None
        if field == "lane_reason" and (
            not isinstance(item.get("lanes"), list) or any(not isinstance(lane, str) for lane in item["lanes"])
        ):
            return None
    return value


def lane_wis(owner: object) -> dict[str, frozenset[str]] | None:
    if not isinstance(owner, str) or not owner:
        return None
    try:
        registrations = lane_records.list_resources(owner)
        if registrations["errors"]:
            return None
        return {
            f"{row['record_path']}:{row['record'].get('created_at', '')}": frozenset(
                map(str, (row["record"].get("selection") or {}).get("lane_wis") or ())
            )
            for row in registrations["records"]
            if row["record"].get("ready") is True and (row["record"].get("integration") or {}).get("phase") != "finalized"
        }
    except OSError, ValueError, AttributeError:
        return None


def lanes(owner: object) -> frozenset[str] | None:
    wis = lane_wis(owner)
    return None if wis is None else frozenset(wis)


def update(directory: pathlib.Path, session_id: str | None, field: str, text: str) -> None:
    state = read_object(directory / "state.json") or {}
    if not session_id or state.get("orchestrator") != session_id:
        raise ValueError("判断の記録は現在のオーケストレーターの会話から行う")
    path = directory / "judgment.json"
    record = read_judgment(path)
    if record is None:
        raise ValueError("現在の判断記録を読み取れない")
    if text and len(text) > 500:
        raise ValueError("判断の本文は500文字以内で指定する")
    if text:
        entry: dict[str, Any] = {"text": text, "at": time.time()}
        if field == "lane_reason":
            current_lanes = lanes(state.get("supervisor_id"))
            if current_lanes is None:
                raise ValueError("現在のレーン登録を確かめられない")
            entry["lanes"] = sorted(current_lanes)
        record[field] = entry
    else:
        record.pop(field, None)
    atomic_write(path, json.dumps(record, ensure_ascii=False))
