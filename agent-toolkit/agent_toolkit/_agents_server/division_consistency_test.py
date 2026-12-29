from __future__ import annotations

import datetime
import json
import pathlib
import re
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import progress_status
from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop import cli, lane_presence, queue_progress, repository_counts, runner, snapshot
from agent_toolkit._atk.loop_state import publication_scope, service
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import assignments, listing_candidates
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.atk_support import _setup_notes, _write_awi_file
from agent_toolkit._testing.wi_entry_files import HELD_LEASE, entry_path

REPO = "github.com/example/foo"
DIVISIONS = "未割当2件、一括着手可1件、レーンに割り当て済み2件、他のセッションが処理中1件、公開担当の取り込み待ち1件"
SURPLUS_LANES = "使用中1/上限1（担当が動作中1・担当停止0・回収待ち0）"
LANES = f"使用中3/上限1（担当が動作中1・担当停止1・回収待ち1）、余り枠のレーン {SURPLUS_LANES}"


def _name(number: int) -> str:
    return f"20261201-000000-{number:03d}.md"


def _change(notes: pathlib.Path, name: str, old: str, new: str) -> None:
    path = entry_path(notes, name)
    path.write_text(path.read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8")


@pytest.fixture(name="place")
def _place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    repo = git_repository.init_repository(tmp_path / "repo", origin=f"https://{REPO}.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({str(repo): {"edit": "allow", "process_loop": True}}))
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    unassigned, together, running, stopped, elsewhere, merge, idle, done = map(_name, range(1, 9))
    for name in (unassigned, together, running, stopped, elsewhere, merge, idle, done):
        _write_awi_file(notes, name)
    _change(notes, together, "type: awi\n", f"type: awi\ndepends_on: [{unassigned}]\n")
    _change(notes, elsewhere, "state: inbox\n", f"state: processing\n{HELD_LEASE}")
    _change(notes, merge, "type: awi\n", "type: awi\nmerge_branch: feat/done\n")
    _change(notes, idle, "type: awi\n", "type: awi\npriority: low\n")
    _change(notes, done, "state: inbox\n", "state: adopted\n")
    git_repository.init_repository(notes, initial_branch="main")
    git_repository.commit_all(notes, "queue")
    monkeypatch.setattr(publication_scope, "responsible", lambda _repo: False)

    common = lane_records.common(repo)
    lanes = tmp_path / "lanes"
    records = [
        (lanes / "lane-01.json", {"wis": [running]}, {"worker_running": True, "delete_action": "retained"}),
        (lanes / "lane-02.json", {"wis": [stopped]}, {"worker_running": False, "delete_action": "retained"}),
        (lanes / "lane-03.json", {"wis": [done], "processed_wis": [done]}, {"delete_action": "removable"}),
        (lanes / "improvement-lane-01.json", {"wis": [], "subscription_only": "claude"}, {"worker_running": True}),
    ]
    listed = [
        {
            "record_path": str(path),
            "record": {"lane": path.stem, "common_dir": common, "base_branch": "main", "ready": True, **record},
        }
        for path, record, _row in records
    ]
    rows = [
        {"lane": path.stem, "record_path": str(path), "delegate_sessions": [], "remaining_wis": record["wis"], **row}
        for path, record, row in records
    ]
    for module in (lane_records, assignments):
        monkeypatch.setattr(module, "list_resources", lambda: {"records": listed, "errors": []})
    monkeypatch.setattr(lane_presence, "resources", lambda: (rows, False))

    directory = tmp_path / "supervisor"
    directory.mkdir()
    (directory / "state.json").write_text(json.dumps({"orchestrator": "first", "supervisor_id": "sup"}), encoding="utf-8")
    monkeypatch.setattr(runner, "root", lambda: directory)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    monkeypatch.setattr(service, "status_line", lambda: None)
    monkeypatch.setattr(cli, "claude_guard_line", lambda _now: "")
    monkeypatch.setattr(cli.intake_status, "display_line", lambda: "")
    monkeypatch.setattr(progress_status, "_coordinator", lambda: (None, {}))
    return notes


def _run(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    with pytest.raises(SystemExit) as result:
        atk.main(list(argv), home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    return capsys.readouterr().out


def _line(text: str) -> str:
    match = re.search(rf"{re.escape(REPO)}: (.+?)(?:（通常のレーンのWI.*)?$", text, re.MULTILINE)
    assert match is not None, text
    return match.group(1)


def test_every_command_counts_the_same_divisions_and_lanes(
    tmp_path: pathlib.Path, place: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expected = f"{DIVISIONS}。レーン {LANES}"

    candidates = _run(tmp_path, capsys, "wi", "process-loop", "candidates")
    assert f"\n{REPO}: {DIVISIONS}\n" in candidates

    monkeypatch.setenv("AI_AGENT", "1")
    structured = json.loads(_run(tmp_path, capsys, "status"))
    (row,) = structured["repositories"]
    assert _line(row["line"]) == expected
    assert row["lanes"]["used"] == 3 and row["lanes"]["limit"] == lane_records.lane_limit(place.parent / "repo", "main")
    assert row["lane_wis"] == [1, 1, 1], "余り枠のレーンは通常のレーンに数えない"
    monkeypatch.delenv("AI_AGENT")
    assert _line(_run(tmp_path, capsys, "status")) == expected

    assert _line(_run(tmp_path, capsys, "wi", "process-loop", "status", "--local")) == expected
    data = snapshot.collect(runner.root(), place)
    assert _line(snapshot.format_text(data)) == expected

    operations = wi_operations.Operations(place)
    now = datetime.datetime.now().timestamp()
    listed, _warnings = operations.entries_with_warnings({"status": "active"})
    counts = {"unstarted": 5, "waiting": 1, "processing": 1}
    assert queue_progress.state_counts(listed) == counts
    _write_awi_file(place, _name(20))
    _change(place, _name(20), REPO, "github.com/example/other")
    calls: list[object] = []
    configured = listing_candidates.configured_repo_snapshot

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return configured(*args, **kwargs)

    monkeypatch.setattr(listing_candidates, "configured_repo_snapshot", counted)
    rows = repository_counts.repositories(operations.private_notes, operations.scan_entries, now)
    assert rows is not None and len(rows) == 1 and len(calls) == 1
    shown = rows[0]
    assert (shown["name"], shown["repo"], shown["branch"], shown["summary"]) == (REPO, REPO, None, expected)
    assert shown["counts"] == counts
    assert shown["lanes"] == {
        "used": 3,
        "limit": 1,
        "states": {"担当が動作中": 1, "担当停止": 1, "回収待ち": 1},
        "text": LANES,
        "surplus": {
            "used": 1,
            "limit": 1,
            "states": {"担当が動作中": 1, "担当停止": 0, "回収待ち": 0},
            "text": SURPLUS_LANES,
        },
    }


def test_lane_limit_with_no_candidates_matches_lane_create(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", origin=f"https://{REPO}.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({str(repo): {"edit": "allow", "process_loop": True}}))
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    git_repository.init_repository(notes, initial_branch="main", files={"README.md": "notes\n"})
    for module in (lane_records, assignments):
        monkeypatch.setattr(module, "list_resources", lambda: {"records": [], "errors": []})
    monkeypatch.setattr(lane_presence, "resources", lambda: ([], False))
    monkeypatch.setattr(progress_status, "_coordinator", lambda: (None, {}))
    monkeypatch.setenv("AI_AGENT", "1")
    lanes: dict[str, Any] = json.loads(_run(tmp_path, capsys, "status"))["repositories"][0]["lanes"]
    assert (lanes["used"], lanes["limit"]) == (0, lane_records.lane_limit(repo, "main")) == (0, 1)


@pytest.mark.parametrize("via_submit", [True, False])
def test_a_returned_wi_leaves_its_unfinished_lane_at_once(
    tmp_path: pathlib.Path,
    place: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    via_submit: bool,
) -> None:
    running, stopped = _name(3), _name(4)
    rows = assignments.list_resources()["records"]
    rows[0]["record"]["wis"] = [running, stopped]
    if via_submit:
        rows[0]["record"]["treatments"] = {running: "return"}
    else:
        rows[0]["record"][assignments.RETURNED_KEY] = [{"wi": running, "at": 100.0}]
    rows[1]["record"]["wis"] = []

    candidates = _run(tmp_path, capsys, "wi", "process-loop", "candidates")

    assert "未割当3件" in candidates and "レーンに割り当て済み1件" in candidates
    queued = candidates.partition("## 割り当ての列")[2]
    assert running in queued and stopped not in queued
    assert assignments.remaining_wis() == {stopped}
    monkeypatch.setenv("AI_AGENT", "1")
    (row,) = json.loads(_run(tmp_path, capsys, "status"))["repositories"]
    assert "未割当3件" in row["line"] and place.is_dir()
