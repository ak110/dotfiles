from __future__ import annotations

import json
import pathlib
import re
import sqlite3
import time
from typing import Any, NotRequired, TypedDict, TypeGuard

from agent_toolkit._atk.loop import agent_names
from agent_toolkit._atk.loop_state import state_file
from agent_toolkit._atk.wi import assignments
from agent_toolkit._common import agents_db
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check

_WRITTEN_AGENT = re.compile(rf"(?<![0-9A-Za-z-]){agents_db.ID_PREFIX}[0-9a-f]{{8}}[0-9a-f-]*")
_PROGRESS = re.compile(r"(?:実行|処理|稼働|動作|作業|進行|起票|起草|反証|調査|点検|依頼|提出|取り込み|扱い)中|起動済み")
_LANE = re.compile(r"(?:improvement-)?lane-[0-9]{2}(?=-)")


class LaneReason(TypedDict):
    text: str
    at: float
    lanes: list[str]
    parts: NotRequired[dict[str, str]]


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
        parts = item.get("parts", {})
        if not isinstance(parts, dict) or any(not isinstance(text, str) for text in parts.values()):
            return False
    return True


def lanes() -> frozenset[str] | None:
    wis = assignments.lane_wis()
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


def running_agents(text: str, orchestrator: str | None) -> list[str]:
    written = tuple(_WRITTEN_AGENT.findall(text))
    progress = [sentence for sentence in re.split(r"[。\n;]", text) if _PROGRESS.search(sentence)]
    if not written and not progress:
        return []
    try:
        rows = agents_db.rows(states=("starting", "active"))
    except OSError, sqlite3.Error:
        return []
    return [
        f"{agent_names.name(row)}（{row['session_id']}）"
        for row in rows
        if row["session_id"] != orchestrator
        and ((written and row["session_id"].startswith(written)) or _named(str(row.get("label") or ""), progress))
    ]


def _named(label: str, sentences: list[str]) -> bool:
    if not label:
        return False
    lane = _LANE.match(label)
    name = re.escape(lane.group() if lane else label)
    pattern = re.compile(rf"(?<![0-9A-Za-z-]){name}(?!-?[0-9A-Za-z])" if lane is None else rf"(?<![0-9A-Za-z-]){name}(?![0-9])")
    return any(pattern.search(sentence) for sentence in sentences)


def update_lane_reason(directory: pathlib.Path, session_id: str | None, text: str, *, part: str | None = None) -> list[str]:
    """`text`には全部の部分をつないだ文を持つ。部分を知らないバージョンのホストの画面も、`text`だけを読んで表示する。
    pyfltr: allow-comment(判断の理由)
    """
    record = _current_record(directory, session_id)
    path = directory / "judgment.json"
    parts: dict[str, str] = {}
    if part is not None and (saved := record.get("lane_reason")) is not None:
        parts = dict(saved.get("parts", {"": saved["text"]}))
    if text:
        parts[part or ""] = text
    else:
        parts.pop(part or "", None)
    if parts:
        current_lanes = lanes()
        if current_lanes is None:
            raise ValueError("現在のレーン登録を確かめられない")
        joined = "\n\n".join(f"【{name}】\n{body}" if name else body for name, body in parts.items())
        record["lane_reason"] = {"text": joined, "at": time.time(), "lanes": sorted(current_lanes), "parts": parts}
    else:
        record.pop("lane_reason", None)
    atomic_write(path, json.dumps(record, ensure_ascii=False))
    return list(parts)
