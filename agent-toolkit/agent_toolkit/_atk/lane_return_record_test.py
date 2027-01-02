from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.wi.mutations import transitions as wi_transitions
from agent_toolkit._common import state_paths
from agent_toolkit._testing import wi_entry_files

_RETURNED = "20261207-133253-001.md"
_WORKING = "20261207-140920-001.md"


def _registered(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, lane_id: str, wis: list[str]) -> pathlib.Path:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    directory = lane_records.record_directory("/tmp/repo/.git", "main")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{lane_id}.json"
    record = {"lane": lane_id, "record_path": str(path), "wis": wis}
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return path


def test_returns_are_recorded_only_in_lanes_allocating_the_wi_and_replace_older_ones(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _registered(monkeypatch, tmp_path, "lane-20261207-133253-001", [_RETURNED, _WORKING])
    other = _registered(monkeypatch, tmp_path, "lane-20261207-140000-001", ["20261207-150000-001.md"])
    before = other.read_bytes()

    assert lane_records.record_returns({_RETURNED}, 100.0) == ["lane-20261207-133253-001"]
    assert lane_records.record_returns({_RETURNED}, 200.0) == ["lane-20261207-133253-001"]

    record = json.loads(owner.read_text(encoding="utf-8"))
    assert record[lane_records.RETURNED_KEY] == [{"wi": _RETURNED, "at": 200.0}], "最後の返却だけを残す"
    assert record["wis"] == [_RETURNED, _WORKING], "割当とWIは変えない"
    assert other.read_bytes() == before


def test_return_during_integration_warns_and_keeps_the_return(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _registered(monkeypatch, tmp_path, "lane-20261207-133253-001", [_RETURNED])
    other = _registered(monkeypatch, tmp_path, "lane-20261207-140000-001", [_WORKING])
    with lane_records.lane_locked(path):
        wi_transitions._record_lane_returns([_RETURNED, _WORKING])  # noqa: SLF001
    error = capsys.readouterr().err
    assert "返却として残せなかった" in error
    assert 'source="lane-return-record"' in error
    assert "--discard" in error, "差し戻しを再発行せずに進められる回収の手段を示す"
    assert lane_records.RETURNED_KEY not in json.loads(path.read_text(encoding="utf-8"))
    assert error.count(path.stem) == 1 and other.stem not in error and _WORKING not in error
    assert _RETURNED in error and "再実行" not in error
    assert [entry["wi"] for entry in json.loads(other.read_text(encoding="utf-8"))[lane_records.RETURNED_KEY]] == [_WORKING]


@pytest.mark.parametrize(("state", "settled"), [("inbox", True), ("hold", True), ("processing", False)])
def test_a_returned_wi_stays_settled_until_it_is_processed_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, state: str, settled: bool
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path))
    wi_entry_files.entry_path(tmp_path, _RETURNED, state=state).write_text(
        f"---\ntype: awi\nstate: {state}\n---\n\n# 差し戻したWI\n", encoding="utf-8"
    )
    path = tmp_path / "lane.json"
    record = {"common_dir": "/tmp/repo/.git", "base_branch": "main", "record_path": str(path), "wis": [_RETURNED]}

    assert lane_records.settled_wis(record, {_RETURNED}) == set(), "返却の記録がなければ、処置済みとしない"
    returned = {lane_records.RETURNED_KEY: [{"wi": _RETURNED, "at": 100.7}]}
    assert lane_records.settled_wis(record | returned, {_RETURNED}) == ({_RETURNED} if settled else set())
