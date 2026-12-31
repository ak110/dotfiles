from __future__ import annotations

import contextlib
import datetime
import itertools
import json
import pathlib
import re
import sqlite3
import time
from collections.abc import Collection, Mapping
from typing import Any, NotRequired, TypedDict, TypeGuard

from agent_toolkit._atk.loop import agent_names
from agent_toolkit._atk.loop_state import state_file
from agent_toolkit._atk.wi import assignments
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_REJECTED
from agent_toolkit._common import agents_db, agents_db_reads, wi_archive
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

_WRITTEN_AGENT = re.compile(rf"(?<![0-9A-Za-z-]){agents_db.ID_PREFIX}[0-9a-f]{{8}}[0-9a-f-]*")
_PROGRESS = re.compile(
    r"(?:実行|処理|稼働|動作|作業|進行|起票|起草|反証|調査|点検|依頼|提出|取り込み|扱い)中|起動(?:済み|した|\s*[:：]|$)|(?:件|本|人)起動(?!する|し直)"
)
_WRITTEN_WI = re.compile(r"(?<![0-9-])[0-9]{8}-[0-9]{6}-[0-9]{3,}(?![0-9])")
_SHORT_WI = re.compile(r"(?<![0-9-])[0-9]{6}-[0-9]{3,}(?![0-9-])")
_SHORT_WI_DAYS = 14
_STALE_SECONDS = 24 * 3600.0
SURVEY_PART = "調査"
_LANE = re.compile(r"(?:improvement-)?lane-[0-9]{2}(?=-)")


class LaneReason(TypedDict):
    text: str
    at: float
    lanes: list[str]
    parts: NotRequired[dict[str, str]]
    part_at: NotRequired[dict[str, float]]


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
        part_at = item.get("part_at", {})
        if not isinstance(part_at, dict) or any(type(at) not in (int, float) for at in part_at.values()):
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


def part_times(reason: LaneReason) -> dict[str, float]:
    """部分ごとの時刻を持たない記録では、どの部分も全体の時刻より後には書かれていない。 pyfltr: allow-comment(判断の理由)"""
    known = reason.get("part_at", {})
    return {name: known.get(name, reason["at"]) for name in parts_of(reason)}


def parts_of(reason: LaneReason) -> dict[str, str]:
    return reason.get("parts", {"": reason["text"]})


def join_parts(parts: Mapping[str, str]) -> str:
    return "\n\n".join(f"【{name}】\n{body}" if name else body for name, body in parts.items())


def arrangements(reason: LaneReason) -> dict[str, str]:
    """終わった調査の記録は、次の調査を頼む時だけ使い、件数が増え続ける。 pyfltr: allow-comment(判断の理由)"""
    return {name: body for name, body in parts_of(reason).items() if not name.startswith(SURVEY_PART)}


def ended_parts(reason: LaneReason, private_notes: pathlib.Path) -> list[tuple[str, list[str]]]:
    parts = arrangements(reason)
    ended = ended_references("\n".join(parts.values()), private_notes, agents=("done", "closed"))
    found = [(name, [item for item in ended if item.removesuffix(".md") in body]) for name, body in parts.items()]
    return [(name, items) for name, items in found if items]


def stale_parts(reason: LaneReason, now: float) -> list[tuple[str, float]]:
    return [
        (name or "名前なし", now - at)
        for name, at in part_times(reason).items()
        if now - at >= _STALE_SECONDS and not name.startswith(SURVEY_PART)
    ]


def ended_references(
    text: str, private_notes: pathlib.Path, *, agents: Collection[agents_db_reads.State] = ("closed",)
) -> list[str]:
    """WIは日付を省いて書かれることが多いため、最近の日付を補って探す。 pyfltr: allow-comment(判断の理由)"""
    today = datetime.date.fromtimestamp(time.time())
    days = [today - datetime.timedelta(days=back) for back in range(_SHORT_WI_DAYS)]
    written = {f"{stem}.md": [f"{stem}.md"] for stem in _WRITTEN_WI.findall(text)}
    written |= {short: [f"{day:%Y%m%d}-{short}.md" for day in days] for short in _SHORT_WI.findall(text)}
    try:
        archived = wi_archive.records(private_notes, itertools.chain(*written.values())) if written else {}
    except ActionableError:
        archived = {}
    found = [
        label
        for label, names in written.items()
        if next((ended for name in names if (ended := name in archived or _finished(private_notes, name)) is not None), False)
    ]
    with contextlib.suppress(OSError, sqlite3.Error):
        found += agents_db_reads.agents_all_in(agents, dict.fromkeys(_WRITTEN_AGENT.findall(text)))
    return found


def _finished(private_notes: pathlib.Path, name: str) -> bool | None:
    from agent_toolkit._atk.wi import layout  # noqa: PLC0415

    if (path := layout.unique_dated_entry_path(private_notes, name)) is None:
        return None
    try:
        return layout.entry_state_of(path) in (WI_STATE_ADOPTED, WI_STATE_REJECTED)
    except ActionableError, OSError, UnicodeDecodeError:
        return False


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


def _without_heading(name: str, body: str) -> str:
    heading, rest = f"【{name}】", body.strip()
    while name and rest.startswith(heading):
        rest = rest.removeprefix(heading).lstrip()
    return rest or body


def update_lane_reason(
    directory: pathlib.Path, session_id: str | None, text: str, *, part: str | None = None
) -> list[str] | None:
    """`text`には全部の部分をつないだ文を持つ。部分を知らないバージョンのホストの画面も、`text`だけを読んで表示する。
    pyfltr: allow-comment(判断の理由)
    """
    record = _current_record(directory, session_id)
    path = directory / "judgment.json"
    parts: dict[str, str] = {}
    times: dict[str, float] = {}
    now = time.time()
    if part is not None and (saved := record.get("lane_reason")) is not None:
        parts = {name: _without_heading(name, body) for name, body in parts_of(saved).items()}
        times = part_times(saved)
    if not text and part is not None and part not in parts:
        return None
    if text:
        parts[part or ""] = _without_heading(part or "", text)
        times[part or ""] = now
    else:
        parts.pop(part or "", None)
    if parts:
        current_lanes = lanes()
        if current_lanes is None:
            raise ValueError("現在のレーン登録を確かめられない")
        record["lane_reason"] = {
            "text": join_parts(parts),
            "at": now,
            "lanes": sorted(current_lanes),
            "parts": parts,
            "part_at": {name: times[name] for name in parts},
        }
    else:
        record.pop("lane_reason", None)
    atomic_write(path, json.dumps(record, ensure_ascii=False))
    return list(parts)
