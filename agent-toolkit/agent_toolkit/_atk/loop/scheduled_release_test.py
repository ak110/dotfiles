import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent_toolkit._atk.loop import scheduled_release as schedule
from agent_toolkit._atk.loop import supervisor_records


def test_skip_requires_candidate_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    evidence = {"exit": 1, "cutoff": "cut", "candidate": None, "reason": "変更なし"}
    assert schedule.verdict(tmp_path, "cut", evidence, {}) == "候補なし（変更なし）"
    assert schedule.verdict(tmp_path, "other", evidence, {}) is None
    evidence["exit"] = 2
    assert schedule.verdict(tmp_path, "cut", evidence, {}) is None
    candidate = {"exit": 0, "cutoff": "cut", "candidate": "abc", "ci_run": "url"}
    result = {"candidate": "abc", "outcome": "未公開"}
    assert schedule.verdict(tmp_path, "cut", candidate, result) is None
    monkeypatch.setattr(schedule, "_ancestor", lambda repo, commit, head: commit == "cause")
    result.update(outcome="regression", wi="issue", cause="cause", fix="fix")
    assert "既知の退行" in (schedule.verdict(tmp_path, "cut", candidate, result) or "")
    result["fix"] = "cause"
    assert schedule.verdict(tmp_path, "cut", candidate, result) is None


def test_publication_retries_after_busy_and_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / ".claude/skills/release-dotfiles/scheduled.md"
    marker.parent.mkdir(parents=True)
    marker.touch()
    monkeypatch.setattr(schedule.publication_scope, "repositories", lambda: {"repo": {"path": str(tmp_path)}})
    monkeypatch.setattr(schedule.publisher, "get_publisher", lambda name: schedule.publisher.here())
    monkeypatch.setattr(schedule, "_busy", Mock(side_effect=[True, False, False]))
    ops = Mock()
    ops.start.side_effect = [supervisor_records.Launch("failed"), supervisor_records.Launch("started", "publication")]
    ops.info.return_value = supervisor_records.SessionInfo("running")
    for offset in range(4):
        schedule.advance(tmp_path, ops, "owner", 1797779137 + offset * 61)
    assert ops.start.call_count == 2
    assert ops.start.call_args.args[1]["subagent_md_path"] == "publication"
    assert "判定中" in schedule.history(tmp_path)[0]
    args = ops.start.call_args.args[1]["extra_params"]
    receipt = Path(args["引き継ぎ記録先"]).with_name("candidate.json")
    cutoff = schedule._iso(schedule.process_loop_release.release_cutoff(1797779137)[0])
    receipt.write_text(json.dumps({"cutoff": cutoff, "candidate": None, "exit": 1, "reason": "公開済み"}), encoding="utf-8")
    successor = Mock()
    successor.info.return_value = supervisor_records.SessionInfo("completed")
    for offset in (4, 5):
        schedule.advance(tmp_path, successor, "owner", 1797779137 + offset * 61)
    successor.start.assert_not_called()
    assert "候補なし（公開済み）" in schedule.history(tmp_path)[0]
