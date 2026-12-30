from __future__ import annotations

import pathlib
import re
import typing
from collections.abc import Mapping

from agent_toolkit._atk import lane_records
from agent_toolkit._common import agents_db, json_file, session_registry, wi_layout

OWNER_RECORD_INPUT = "所有登録"

LANE_INPUT = "レーン識別子"

WRITE_ROLE = "exec"

LANE_ROLES = frozenset((WRITE_ROLE, "exec-review", "ui-ux-review", "reader-fit-review"))


def _read(path: pathlib.Path) -> dict[str, typing.Any] | None:
    record = json_file.read_object(path)
    if record is None or not isinstance(record.get("lane"), str) or lane_records.recovered(record):
        return None
    return record


def lane_record(cwd: str, inputs: Mapping[str, str] | None = None) -> dict[str, typing.Any] | None:
    owner = (inputs or {}).get(OWNER_RECORD_INPUT, "").strip()
    if owner and (record := _read(pathlib.Path(owner))) is not None:
        return record
    try:
        base = pathlib.Path(cwd).resolve()
    except OSError:
        return None
    for entry in lane_records.list_resources()["records"]:
        record = entry["record"]
        worktree = record.get("worktree")
        if not isinstance(worktree, str) or not isinstance(record.get("lane"), str) or lane_records.recovered(record):
            continue
        path = pathlib.Path(worktree)
        if base == path or path in base.parents:
            return record
    return None


def subscription_only(cwd: str, inputs: Mapping[str, str] | None = None) -> str | None:
    record = lane_record(cwd, inputs)
    return None if record is None else record.get("subscription_only")


def label(record: Mapping[str, typing.Any], role: str) -> str:
    return f"{lane_records.display_lane(dict(record))}-{role}"


def role_label(cwd: str, role: str, inputs: Mapping[str, str]) -> str | None:
    if role not in LANE_ROLES:
        return None
    record = lane_record(cwd, inputs)
    if record is not None:
        return label(record, role)
    lane = inputs.get(LANE_INPUT, "").strip()
    return f"{lane}-{role}" if lane_records.LANE_SLOT.fullmatch(lane) else None


_NUMBERED = re.compile(r"(?:improvement-)?lane-[0-9]{2}-(?P<name>.+)")


def numbered(name: str | None) -> bool:
    return name is not None and _NUMBERED.fullmatch(name) is not None


def caller_in_same_lane(
    cwd: str,
    caller_session_id: str | None,
    *,
    caller_cwd: str | None = None,
    delegated: bool = False,
) -> bool:
    target = lane_record(cwd)
    if target is None:
        return False
    target_key = target.get("record_path") or target.get("lane")
    source_cwd = _session_cwd(caller_session_id) if caller_session_id else None
    if source_cwd is None and delegated and caller_cwd:
        source_cwd = caller_cwd
    if not source_cwd:
        return False
    caller_lane = lane_record(source_cwd)
    return caller_lane is not None and (caller_lane.get("record_path") or caller_lane.get("lane")) == target_key


def _session_cwd(session_id: str) -> str | None:
    if (seat := agents_db.seat(session_id)) is not None and (row := agents_db.read(seat)) is not None:
        cwd = row.get("cwd")
        if isinstance(cwd, str) and cwd:
            return cwd
    info = session_registry.resolve(session_id).resume_info
    return info.cwd if info is not None and info.cwd else None


def write_label(cwd: str, explicit: str | None = None, *, caller_in_same_lane: bool = False) -> str | None:
    record = lane_record(cwd)
    if record is None or _is_wi_name(explicit):
        return explicit
    if not explicit:
        return None if caller_in_same_lane else label(record, WRITE_ROLE)
    numbered = _NUMBERED.fullmatch(explicit)
    return label(record, numbered["name"] if numbered is not None else explicit)


def choose(lane_label: str | None, explicit: str | None) -> str | None:
    return explicit if _is_wi_name(explicit) else lane_label or explicit


def _is_wi_name(explicit: str | None) -> bool:
    # WI名の明示ラベルは、WIのユーザーコメントのモデル指定を後任・追送で照合する鍵のため保つ。
    # pyfltr: allow-comment(判断の理由)
    return explicit is not None and wi_layout.DATED_NAME.fullmatch(f"{explicit}.md") is not None
