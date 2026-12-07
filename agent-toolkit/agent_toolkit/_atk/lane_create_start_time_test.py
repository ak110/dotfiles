import json
import pathlib

import pytest

from agent_toolkit._atk import lane, lane_create
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke, _selection, allow_lanes


def test_lane_create_records_time_and_fills_legacy_record_without_resetting_ready_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(lane.SESSION_ENV, "lane-start-time")
    allow_lanes(monkeypatch, 2)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected, integrated=False)
    first_time = "2026-12-03T09:00:00+09:00"
    second_time = "2026-12-03T09:10:00+09:00"
    legacy_time = "2026-12-03T09:20:00+09:00"
    timestamps = iter((first_time, second_time, legacy_time))
    monkeypatch.setattr(lane_create, "_initial_launch_time", lambda: next(timestamps))
    create = ("create", "--integration-worktree", str(repo), "--selection-file", str(selected), "--lane")

    code, first, stderr = _invoke(capsys, *create, "lane-01")
    assert code == 0 and first["lane_started_at"] == first_time, stderr
    code, resumed, stderr = _invoke(capsys, *create, "lane-01")
    assert code == 0 and resumed["reused"] and resumed["lane_started_at"] == first_time, stderr
    code, other, stderr = _invoke(capsys, *create, "lane-02")
    assert code == 0 and other["lane_started_at"] == second_time, stderr

    first_path = pathlib.Path(first["record_path"])
    saved = json.loads(first_path.read_text(encoding="utf-8"))
    del saved["lane_started_at"]
    first_path.write_text(json.dumps(saved), encoding="utf-8")
    code, restored, stderr = _invoke(capsys, *create, "lane-01")
    assert code == 0 and restored["reused"] and restored["lane_started_at"] == legacy_time, stderr
    assert json.loads(first_path.read_text(encoding="utf-8"))["lane_started_at"] == legacy_time
    assert json.loads(pathlib.Path(other["record_path"]).read_text(encoding="utf-8"))["lane_started_at"] == second_time
