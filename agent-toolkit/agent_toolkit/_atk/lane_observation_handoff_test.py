"""選定原本を持たない割当で、公開後の観測を待つWIを割当から外す操作を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane, lane_records
from agent_toolkit._atk.wi.mutations import transitions as wi_transitions
from agent_toolkit._common import state_paths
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


def _registered(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, lane_id: str, wis: list[str]) -> pathlib.Path:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    directory = lane_records.record_directory("/tmp/repo/.git", "main")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{lane_id}.json"
    record = {"lane": lane_id, "record_path": str(path), "selection_file": None, "wis": wis}
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return path


def _positions(monkeypatch: pytest.MonkeyPatch, *results: dict[str, tuple[int, str]]) -> None:
    """返却を記録する時に読む状態遷移の通し番号を、呼び出しごとに順に返す。  pyfltr: allow-comment"""
    remaining = list(results)
    monkeypatch.setattr(lane_records._lease, "unique_dated_entry_path", lambda _notes, name: pathlib.Path(name))  # noqa: SLF001  # pylint: disable=protected-access
    monkeypatch.setattr(lane_records._lease, "transition_positions", lambda _notes, _paths: remaining.pop(0))  # noqa: SLF001  # pylint: disable=protected-access


def test_returns_are_recorded_only_in_lanes_allocating_the_wi_and_replace_older_ones(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _registered(monkeypatch, tmp_path, "lane-20261207-133253-001", [_DEFERRED, _WORKING])
    other = _registered(monkeypatch, tmp_path, "lane-20261207-140000-001", ["20261207-150000-001.md"])
    before = other.read_bytes()
    _positions(monkeypatch, {_DEFERRED: (2, "return")}, {_DEFERRED: (4, "return")}, {_DEFERRED: (5, "start")})

    assert lane_records.record_returns({_DEFERRED}, 100.0) == ["lane-20261207-133253-001"]
    assert lane_records.record_returns({_DEFERRED}, 200.0) == ["lane-20261207-133253-001"]
    assert lane_records.record_returns({_DEFERRED}, 300.0) == [], "最後の遷移が差し戻しでなければ残さない"

    record = json.loads(owner.read_text(encoding="utf-8"))
    assert record[lane_records.RETURNED_KEY] == [{"wi": _DEFERRED, "at": 200.0, "transitions": 4}], "最後の返却だけを残す"
    assert record["wis"] == [_DEFERRED, _WORKING], "割当とWIは変えない"
    assert other.read_bytes() == before


def test_return_during_integration_warns_and_keeps_the_return(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """統合中で登録を書けなくても差し戻しは成立したまま、発火元付きの警告で保持される理由を示す。  pyfltr: allow-comment"""
    path = _registered(monkeypatch, tmp_path, "lane-20261207-133253-001", [_DEFERRED])
    _positions(monkeypatch, {_DEFERRED: (2, "return")})
    with lane_records.lane_locked(path):
        wi_transitions._record_lane_returns([_DEFERRED])  # noqa: SLF001  # pylint: disable=protected-access
    error = capsys.readouterr().err
    assert "返却として残せなかった" in error
    assert 'source="lane-return-record"' in error
    assert "--discard" in error, "差し戻しを再発行せずに進められる回収の手段を示す"
    assert lane_records.RETURNED_KEY not in json.loads(path.read_text(encoding="utf-8"))
