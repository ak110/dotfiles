"""レーン所属の起動へ、所有登録の表示番号を付けた`lane-NN-<名前>`の担当名を付ける。 pyfltr: allow-comment

割当の識別子（選定の`レーン`）と表示番号は寿命が異なるため、名前の番号は現在の所有登録から得る。
所有登録の入力が無い起動は、作業ディレクトリを含む有効な所有登録の作業ツリーからレーン所属を判定する。
役割文書の起動はレーンの役割を名前にし、自由本文の起動は呼び出し側の名前（省けば`exec`）に番号を付ける。
レーンに属さない起動は呼び出し側の名前をそのまま使う。
"""

from __future__ import annotations

import json
import pathlib
import re
import typing
from collections.abc import Mapping

from agent_toolkit._atk import lane_records
from agent_toolkit._common import wi_layout

OWNER_RECORD_INPUT = "所有登録"

LANE_INPUT = "レーン識別子"

WRITE_ROLE = "exec"

LANE_ROLES = frozenset((WRITE_ROLE, "exec-review", "usability-review", "reader-fit-review"))


def _read(path: pathlib.Path) -> dict[str, typing.Any] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("lane"), str) or lane_records.recovered(record):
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


_NUMBERED = re.compile(r"lane-[0-9]{2}-(?P<name>.+)")


def write_label(cwd: str, explicit: str | None = None) -> str | None:
    """自由本文の委譲・書き込みの名前。  pyfltr: allow-comment

    レーンでは呼び出し側の名前（省けば`exec`）に今の表示番号を付ける。
    """
    record = lane_record(cwd)
    if record is None or _is_wi_name(explicit):
        return explicit
    if not explicit:
        return label(record, WRITE_ROLE)
    numbered = _NUMBERED.fullmatch(explicit)
    return label(record, numbered["name"] if numbered is not None else explicit)


def choose(lane_label: str | None, explicit: str | None) -> str | None:
    return explicit if _is_wi_name(explicit) else lane_label or explicit


def _is_wi_name(explicit: str | None) -> bool:
    # WI名の明示ラベルは、WIのユーザーコメントのモデル指定を後任・追送で照合する鍵のため保つ。  # pyfltr: allow-comment
    return explicit is not None and wi_layout.DATED_NAME.fullmatch(f"{explicit}.md") is not None
