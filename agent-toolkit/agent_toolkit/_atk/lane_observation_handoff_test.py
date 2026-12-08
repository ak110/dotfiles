"""選定原本を持たない割当で、公開後の観測を待つWIを割当から外す操作を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane, lane_records
from agent_toolkit._testing.lane_support import _invoke

_DEFERRED = "20261207-133253-001.md"
_WORKING = "20261207-140920-001.md"


def _record(tmp_path: pathlib.Path, **fields: Any) -> pathlib.Path:
    path = tmp_path / "lane-20261207-133253-001.json"
    record = {
        "lane": path.stem,
        "record_path": str(path),
        "selection_file": None,
        "wis": [_DEFERRED, _WORKING],
        "integration": {"phase": "finalized"},
        **fields,
    }
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return path


def test_handoff_removes_the_wi_from_the_allocation(tmp_path: pathlib.Path) -> None:
    path = _record(tmp_path)
    assert lane_records.handoff_observations(path, {_DEFERRED}) == [_DEFERRED]
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["wis"] == [_WORKING]
    assert record[lane_records.OBSERVATION_HANDOFF_KEY] == [_DEFERRED]
    assert lane_records.allocation(record)["lane_wis"] == [_WORKING]


@pytest.mark.parametrize(
    ("fields", "names", "message"),
    [
        ({"selection_file": "/notes/selection.yaml"}, {_DEFERRED}, "pick-wi-check --handoff-observation"),
        ({"integration": {"phase": "integrating"}}, {_DEFERRED}, "統合を終えていない"),
        ({"integration": None}, {_DEFERRED}, "統合を終えていない"),
        ({}, {"20261207-000000-009.md"}, "割当に無いWI"),
    ],
)
def test_handoff_keeps_lanes_that_are_not_finished(
    tmp_path: pathlib.Path, fields: dict[str, Any], names: set[str], message: str
) -> None:
    path = _record(tmp_path, **fields)
    before = path.read_bytes()
    with pytest.raises(ValueError, match=message):
        lane_records.handoff_observations(path, names)
    assert path.read_bytes() == before


def test_delete_requires_a_target_for_handoff(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lane.SESSION_ENV, "orchestrator")
    code, _result, error = _invoke(capsys, "delete", "--handoff-observation", _DEFERRED)
    assert code == 2 and "--laneか--recordが必要" in error
