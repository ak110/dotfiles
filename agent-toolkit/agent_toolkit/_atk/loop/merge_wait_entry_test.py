from __future__ import annotations

import json
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.loop import cli, judgment, periodic_commands, runner, service, snapshot, state_file
from agent_toolkit._testing.process_loop_snapshot_support import configure_repository, git, write_wi


@pytest.mark.parametrize("failed_query", [None, "reconcile-remote", "--pull"])
def test_status_and_periodic_queue_share_actual_unassigned_merge_waits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failed_query: str | None
) -> None:
    now = 1_796_640_000
    notes = tmp_path / "private-notes"
    notes.mkdir()
    git(notes, "init", "-b", "main")
    directory = tmp_path / "supervisor"
    directory.mkdir()
    identities = [f"20261207-110000-{n:03}.md" for n in range(1, 9)]
    oldest, second, assigned, held, processing, dependent, ordinary, predecessor = identities
    tails = {
        oldest: "state: inbox\nmerge_branch: feat/oldest",
        second: "state: inbox\nmerge_branch: feat/second",
        assigned: "state: inbox\nmerge_branch: feat/assigned",
        held: "state: hold\nmerge_branch: feat/held",
        processing: "state: processing\nmerge_branch: feat/processing",
        dependent: f"state: inbox\nmerge_branch: feat/dependent\ndepends_on: [{predecessor}]",
        ordinary: "state: inbox",
        predecessor: "state: inbox",
    }
    for name, tail in tails.items():
        write_wi(
            notes / "2026" / "12" / name,
            frontmatter=f"target_repo: github.com/ak110/dotfiles\ntype: awi\n{tail}",
            body="# 合成",
        )
    git(notes, "add", ".")
    git(notes, "commit", "-m", "chore: synthetic queue")
    history = {
        "at": now - 1800,
        "entries": {oldest: {"since": now - 1801, "branch": "feat/oldest", "notified": False}},
    }
    (directory / state_file.NAME).write_text(json.dumps({"merge_wait": history}), encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    configure_repository(tmp_path, monkeypatch)
    monkeypatch.setattr(runner, "root", lambda: directory)
    monkeypatch.setattr(state_file, "is_running", lambda _directory: True)
    monkeypatch.setattr(service, "status_line", lambda: None)
    monkeypatch.setattr(cli, "claude_guard_line", lambda _now: "")
    monkeypatch.setattr(cli.intake_status, "display_line", lambda: "")
    monkeypatch.setattr(cli.time, "time", lambda: now)
    monkeypatch.setattr(judgment, "lane_wis", lambda: {"lane-01": frozenset({assigned})})

    with pytest.raises(SystemExit) as exit_info:
        atk.main(["wi", "process-loop", "status"], home=tmp_path)
    assert exit_info.value.code == 0
    expected = f"未割当のマージ用AWI: 2件、最古 {oldest}、経過 30分1秒（最初の未割当観測から）"
    assert expected in capsys.readouterr().out

    def query(_context: periodic_commands.Context, args: list[str], _timeout: float = 0) -> subprocess.CompletedProcess[str]:
        if failed_query in args:
            return subprocess.CompletedProcess(args, 1, "", "一時的な照会失敗")
        if args == ["wi", "reconcile-remote"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        assert args == ["status", "--pull", "--json"]
        return subprocess.CompletedProcess(args, 0, '{"attention":[{"kind":"lane_underfilled"}],"unconfirmed":[]}', "")

    monkeypatch.setattr(periodic_commands, "_atk", query)
    monkeypatch.setattr(snapshot, "shortfall_lines", lambda *_args, **_kwargs: [])
    result = periodic_commands.execute("queue", periodic_commands.Context(directory, "test", now - 3600, now - 900, notes))
    assert result.handoff and not result.urgent and expected in result.text
    assert ("失敗した" in result.text) is (failed_query is not None)
    # 続きうる別ホストの照合の失敗では、30分を超えた取り込み待ちの通知を止めない。  # pyfltr: allow-comment
    observed = {"at": now, "entries": {oldest: "feat/oldest", second: "feat/second"}}
    assert result.merge_wait == (None if failed_query == "--pull" else observed)
    assert json.loads((directory / state_file.NAME).read_text(encoding="utf-8")) == {"merge_wait": history}


@pytest.mark.parametrize("mixed", [True, False])
def test_queue_message_preserves_the_allocation_instruction(tmp_path: pathlib.Path, mixed: bool) -> None:
    queue = {
        "unassigned": {
            "マージ用": {"count": 2, "oldest": "merge-first.md"},
            "通常": {"count": int(mixed), "oldest": "ordinary.md"},
        }
    }
    heading = "未割当のマージ用AWI: 2件、最古 merge-first.md、経過 30分1秒（最初の未割当観測から）"
    text = "\n".join(snapshot.queue_lines(tmp_path, queue, [], heading))
    assert text.count("全候補の配分と前回から残った理由を確かめる") == 1
    assert text.count("merge-first.md") == 1
    assert ("ordinary.md" in text) == mixed
