from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane, lane_cleanup, lane_publication, lane_records, lane_worktree_cleanup, managed_temp
from agent_toolkit._common import state_paths
from agent_toolkit._testing.lane_support import _invoke, hold_leases

_HEAD = "a" * 40
_WI = "20261217-120000-001.md"


@pytest.fixture
def force_record(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setenv(lane.SESSION_ENV, "synthetic-orchestrator")
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(managed_temp, "create_managed_temp", lambda _prefix: tmp_path)
    directory = lane_records.record_directory(str(tmp_path / "repo/.git"), "main")
    directory.mkdir(parents=True)
    return directory / "lane-20261217-120000-001.json"


def _record(path: pathlib.Path, tmp_path: pathlib.Path, *, history: bool = False) -> dict[str, Any]:
    proof = {
        "phase": "finalized",
        "input": {"target": str(tmp_path / "repo"), "branch": "main"},
        "integrated_head": _HEAD,
    }
    entry = {
        "lane": path.stem,
        "repo": str(tmp_path / "repo"),
        "base_branch": "main",
        "wis": [_WI],
        "integration": {"phase": "finalized"} if history else proof,
        **({lane_publication.UNSENT_FINALIZATIONS: [proof]} if history else {}),
    }
    path.write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    return entry


def _unexpected(*_args: Any, **_kwargs: Any) -> Any:
    pytest.fail("保護されたレーンで回収の操作を呼んだ")


@pytest.mark.parametrize("mismatched", [False, True], ids=["matching-filename", "mismatched-filename"])
@pytest.mark.parametrize("handoff", [False, True], ids=["delete", "delete-and-handoff"])
@pytest.mark.parametrize("history", [False, True], ids=["current", "history"])
def test_force_keeps_unsent_proof_before_cleanup_or_handoff(
    force_record: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    history: bool,
    handoff: bool,
    mismatched: bool,
) -> None:
    entry = _record(force_record, tmp_path, history=history)
    if mismatched:
        entry["lane"] = "lane-20261217-123000-001"
        force_record.write_text(json.dumps(entry), encoding="utf-8")
    before = force_record.read_bytes()
    hold_leases(monkeypatch, {_WI: "another-synthetic-session"})

    def unpublished(work: pathlib.Path, branch: str, head: str) -> str:
        assert (work, branch, head) == (tmp_path / "repo", "main", _HEAD)
        with pytest.raises(ValueError, match="統合が実行中"), lane_records.lane_locked(force_record, blocking=False):
            pytest.fail("所有登録を読む間はロックされている")
        return "追跡refに統合結果が含まれない"

    monkeypatch.setattr(lane_publication, "unpublished_reason", unpublished)
    monkeypatch.setattr(lane_records, "cleanup_repository", _unexpected)
    monkeypatch.setattr(lane_records, "retire_record", _unexpected)
    monkeypatch.setattr(lane_records, "procedure", _unexpected)
    monkeypatch.setattr(lane_records, "sweep", _unexpected)
    monkeypatch.setattr(lane_cleanup, "_remove", _unexpected)
    save = lane_records.save

    def save_result_only(path: pathlib.Path, value: dict[str, Any]) -> None:
        assert path == tmp_path / "cleanup-result.json"
        save(path, value)

    monkeypatch.setattr(lane_records, "save", save_result_only)
    monkeypatch.setattr(lane_records, "assign_observation_handoffs", _unexpected, raising=False)

    options = ("--handoff-observation", _WI) if handoff else ()
    code, result, error = _invoke(capsys, "delete", "--record", str(force_record), "--force", *options)
    assert code == 1 and "未回収" in error
    assert result["removed"] == []
    assert result["pending"] == []
    (retained,) = result["retained"]
    assert retained["record_path"] == str(force_record)
    assert "未送信の範囲を証明" in retained["reason"]
    assert retained["lane"] == force_record.stem
    if mismatched:
        assert retained["declared_lane"] == entry["lane"]
        assert "正しい割当" in retained["next_action"]
        assert "recover" not in retained["next_action"]
    else:
        assert "`atk lane recover`" in retained["next_action"]
        assert "許可がある場合" in retained["next_action"] and "中断の条件" in retained["next_action"]
    assert json.loads(pathlib.Path(result["result_path"]).read_bytes()) == result
    assert force_record.read_bytes() == before


def test_force_with_published_proof_still_records_handoff_and_reaches_cleanup(
    force_record: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original = _record(force_record, tmp_path)
    seen = []

    def remove(path: pathlib.Path, record: dict[str, Any], _lock: lane_records.LaneLock, result: dict, **_kwargs: Any) -> None:
        assert path == force_record
        assert record["wis"] == []
        assert record[lane_records.OBSERVATION_HANDOFF_KEY] == [_WI]
        assert record["integration"] == original["integration"]
        assert json.loads(path.read_bytes()) == record
        seen.append(path)
        result["removed"].append(record["lane"])

    monkeypatch.setattr(lane_publication, "unpublished_reason", lambda *_args: None)
    monkeypatch.setattr(lane_records, "cleanup_repository", lambda _record: tmp_path / "repo")
    monkeypatch.setattr(lane_records, "resource_state", lambda *_args, **_kwargs: lane_records.ResourceState(True, True, True))
    monkeypatch.setattr(lane_worktree_cleanup, "eligibility", lambda *_args, **_kwargs: lane_worktree_cleanup.WorktreeData())
    monkeypatch.setattr(lane_cleanup, "_remove", remove)
    monkeypatch.setattr(lane_records, "retire_record", _unexpected)
    monkeypatch.setattr(lane_records, "sweep", lambda: None)

    code, result, error = _invoke(capsys, "delete", "--record", str(force_record), "--force", "--handoff-observation", _WI)
    assert code == 0, error
    assert result["removed"] == [force_record.stem]
    assert seen == [force_record]
