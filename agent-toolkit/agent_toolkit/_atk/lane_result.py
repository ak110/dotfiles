"""レーンの仕上がりの記録（`atk lane submit`と`lane-run`が書く）の保存と読み取り。  pyfltr: allow-comment

登録と同じディレクトリの`reports/`へ、1件1ファイルで置く。
担当の会話がどう終わっても、オーケストレーターがこの記録とGitの事実で取り込みの完了を確かめられる。
"""

from __future__ import annotations

import json
import pathlib
import time
import typing
from typing import Annotated, Literal

import pydantic

from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check

REPORTS = "reports"

GitOid = Annotated[str, pydantic.Field(pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")]


class Blocker(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(frozen=True)

    kind: str
    detail: str


class LaneResult(pydantic.BaseModel):
    """古い版の報告の、使わなくなった欄は読み飛ばす。  pyfltr: allow-comment"""

    model_config = pydantic.ConfigDict(frozen=True)

    lane_id: str
    phase: Literal["integrated", "submitted", "blocked"]
    """統合先へ取り込んだ・取り込む担当へ渡した・`lane-run`が止まった。  pyfltr: allow-comment"""
    head: GitOid
    summary: str = ""
    branch: str | None = None
    """渡した枝。  pyfltr: allow-comment"""
    integrated_head: GitOid | None = None
    treatments: tuple[str, ...] = ()
    blocker: Blocker | None = None


def reports_directory(record_path: pathlib.Path) -> pathlib.Path:
    return record_path.parent / REPORTS


def parse_report_name(path: pathlib.Path) -> tuple[str, int, str] | None:
    parts = path.stem.rsplit("-", 2)
    if path.suffix != ".json" or len(parts) != 3 or not parts[1].isdigit():
        return None
    return parts[0], int(parts[1]), parts[2]


def read_report(path: pathlib.Path) -> LaneResult:
    return LaneResult.model_validate_json(path.read_text(encoding="utf-8"))


def save(record_path: pathlib.Path, result: LaneResult) -> pathlib.Path:
    """最後に保存した記録と同じ内容なら、新しく作らずにそのパスを返す。  pyfltr: allow-comment"""
    directory = reports_directory(record_path)
    names = [(parsed[1], path) for path in directory.glob("*.json") if (parsed := parse_report_name(path)) is not None]
    own = sorted(item for item in names if item[1].name.startswith(f"{result.lane_id}-{item[0]}-"))
    if own:
        try:
            if read_report(own[-1][1]) == result:
                return own[-1][1]
        except OSError, ValueError:
            pass
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{result.lane_id}-{time.time_ns()}-{result.phase}.json"
    atomic_write(path, result.model_dump_json(indent=2))
    return path


def read_record(record_path: pathlib.Path) -> dict[str, typing.Any]:
    record = json.loads(record_path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError(Check.MISTAKE.explain(f"レーンの登録がJSONオブジェクトではない: {record_path}"))
    missing = [key for key in ("lane", "repo", "branch", "base_branch") if not isinstance(record.get(key), str)]
    if missing:
        raise ValueError(Check.MISTAKE.explain(f"レーンの登録に{'、'.join(missing)}が無い: {record_path}"))
    return record
