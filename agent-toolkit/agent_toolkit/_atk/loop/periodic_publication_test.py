from __future__ import annotations

import json
import pathlib
import subprocess
import types
from collections.abc import Sequence
from typing import Any

import pytest

from agent_toolkit._atk import config_settings, publication_mark
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.loop import (
    boot_state,
    children,
    periodic_commands,
)
from agent_toolkit._atk.loop.periodic_commands_test import (  # noqa: F401
    _REAL_ATK,
    REPO,
    _Atk,
    _atk,
    _context,
    _queue,
    _worktree,
)
from agent_toolkit._common import agents_db, session_registry, state_paths
from agent_toolkit._git import command
from agent_toolkit._testing.agents_server_commands_support import _write_root_sessions
from agent_toolkit._testing.process_loop_snapshot_support import git, write_wi


def _publishing(tree: pathlib.Path, session: str) -> None:
    with pytest.MonkeyPatch.context() as child:
        child.setenv(agents_db.AGENT_ENV, session)
        publication_mark.begin(tree)


def _publication(atk: _Atk, *, publisher: str | None = None, lanes: str = "") -> None:
    sessions = [] if publisher is None else [{"session_id": "publisher-1", "status": publisher, "label": "task"}]
    atk.reply("agents list --json", {"sessions": sessions})
    atk.reply("lane delete --list", lanes)


def test_publication_is_quiet_when_nothing_is_left(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path
) -> None:
    del worktree
    rows = [{"delete_action": "retained", "worker_running": True}, {"delete_action": "recovered_absent"}]
    _publication(atk, lanes="\n".join(json.dumps(row) for row in rows))
    assert not periodic_commands.execute("publication", context).handoff


@pytest.mark.parametrize(("publisher", "handoff"), [(None, True), ("completed", True), ("running", False)])
def test_publication_hands_over_unpublished_commits_without_a_publisher(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path, publisher: str | None, handoff: bool
) -> None:
    git(worktree, "commit", "--allow-empty", "-m", "second")
    _publishing(worktree, "publisher-1")
    _publication(atk, publisher=publisher)
    result = periodic_commands.execute("publication", context)
    assert result.handoff is handoff and (f"{REPO}:develop 1件" in result.text) is handoff


@pytest.mark.parametrize(
    ("role", "where", "handoff"),
    [
        ("publication", "", False),
        ("publication", ".claude/worktrees/release", False),
        ("publication", "../other", True),
        ("exec", "", True),
    ],
)
def test_the_publisher_is_told_by_its_role_and_repository(
    context: periodic_commands.Context,
    atk: _Atk,
    worktree: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    where: str,
    handoff: bool,
) -> None:
    git(worktree, "commit", "--allow-empty", "-m", "second")
    launch = types.SimpleNamespace(task_role=f"/plugin/skills/delegate/roles/{role}.subagent.md", prompt="")
    info = types.SimpleNamespace(launch_info=launch, cwd=str(worktree / where))
    monkeypatch.setattr(session_registry, "resolve", lambda _session: types.SimpleNamespace(resume_info=info))
    _publication(atk)
    atk.reply("agents list --json", {"sessions": [{"session_id": "child", "status": "running", "label": "lane-01"}]})
    assert periodic_commands.execute("publication", context).handoff is handoff


def test_the_agents_child_output_shows_the_running_publisher(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = {"session_id": "publisher-1", "status": "running", "label": "task", "result_available": False}
    _write_root_sessions(state_paths.state_dir(), "sup", [session])
    _publishing(worktree, "publisher-1")
    git(worktree, "commit", "--allow-empty", "-m", "second")
    _publication(atk)

    def run(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert not is_agent_environment(children.environment("sup"))
        return (_REAL_ATK if args[0] == "agents" else atk)(args, **kwargs)

    monkeypatch.setattr(children, "atk", run)
    result = periodic_commands.execute("publication", context)
    assert not result.handoff, result.text
    assert any("publisher-1" in line for line in boot_state._agents("sup", set()))  # noqa: SLF001


def test_missing_worktrees_do_not_hide_other_publication_work(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repositories = config_settings.repository_settings(check_paths=False)
    missing = {"process_loop": True, "path": str(worktree.parent / "missing")}
    entries = {
        "github.com/example/unconfigured": missing,
        "github.com/example/configured": repositories[REPO] | missing,
        **repositories,
    }
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: entries)
    git(worktree, "commit", "--allow-empty", "-m", "second")
    pending = context.directory.parent / "publications" / "dotfiles" / "pending.md"
    pending.parent.mkdir(parents=True)
    pending.write_text("反映待ち", encoding="utf-8")
    assert boot_state.publication_records(context.directory.parent) == [pending]
    _publication(atk, lanes='{"lane": "lane-1", "delete_action": "retained"}')
    result = periodic_commands.execute("publication", context)
    assert result.handoff and "反映待ち" in result.text
    assert "github.com/example/unconfigured" in result.text and "github.com/example/configured" in result.text
    assert f"{REPO}:develop 1件" in result.text and "lane-1" in result.text
    assert result.subject is None


def test_losing_a_worktree_during_inspection_is_not_an_unconfigured_upstream(
    worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = command.run

    def move_before_counting(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "rev-list" in args:
            worktree.rename(worktree.with_name("moved"))
        return run(args, **kwargs)

    monkeypatch.setattr(command, "run", move_before_counting)
    assert periodic_commands.unpublished_refs() == ([], {f"{REPO}:develop": True})


@pytest.mark.parametrize("held", [False, True])
def test_an_unfinished_reflection_waits_only_for_the_publisher_holding_its_record(
    context: periodic_commands.Context,
    atk: _Atk,
    worktree: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    held: bool,
) -> None:
    pending = context.directory.parent / "publications" / "dotfiles" / "pending.md"
    pending.parent.mkdir(parents=True)
    pending.write_text("反映待ち", encoding="utf-8")
    record = pending if held else pending.parent.parent / "other" / "pending.md"
    launch = types.SimpleNamespace(
        task_role="/plugin/skills/delegate/roles/publication.subagent.md", prompt=f"引き継ぎ記録先: {record}（継続）"
    )
    info = types.SimpleNamespace(launch_info=launch, cwd=str(worktree / "../other"))
    monkeypatch.setattr(session_registry, "resolve", lambda _session: types.SimpleNamespace(resume_info=info))
    _publication(atk)
    atk.reply("agents list --json", {"sessions": [{"session_id": "child", "status": "running", "label": "publication"}]})
    assert periodic_commands.execute("publication", context).handoff is not held


@pytest.mark.parametrize(
    ("lanes", "code"),
    [
        ('{"delete_action": "removable"}', 0),
        ('{"delete_action": "retained", "worker_running": false}', 0),
        ('{"delete_action": "retained", "worker_running": false, "can_recover": true}', 0),
        ("", 1),
        ("読めない", 0),
    ],
    ids=["removable", "worker-ended", "recoverable", "failed", "broken"],
)
def test_publication_hands_over_lanes_that_are_left_or_unreadable(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path, lanes: str, code: int
) -> None:
    del worktree
    _publication(atk)
    atk.reply("lane delete --list", lanes, code)
    assert periodic_commands.execute("publication", context).handoff


def test_the_subject_follows_what_is_left_and_not_the_judgment_written_in_the_record(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path
) -> None:
    pending = context.directory.parent / "publications" / "dotfiles" / "pending.md"
    pending.parent.mkdir(parents=True)
    lane = {"lane": "lane-1", "delete_action": "retained", "reason": "回答待ち", "worker_running": False, "idle_seconds": 1}

    def subject(note: str, **changes: Any) -> str | None:
        pending.write_text(note, encoding="utf-8")
        _publication(atk, lanes=json.dumps(lane | changes))
        return periodic_commands.execute("publication", context).subject

    first = subject("反映待ち")
    assert first is not None and subject("反映待ち\n今は公開しない", idle_seconds=1801) == first
    assert subject("反映待ち", reason="取り込みの途中") != first
    git(worktree, "commit", "--allow-empty", "-m", "second")
    second = subject("反映待ち")
    assert second not in {first, None}
    git(worktree, "commit", "--amend", "--allow-empty", "-m", "third")
    assert subject("反映待ち") != second, "公開の後に入った同じ件数の別の変更を、変化と分からない"
    atk.reply("lane delete --list", "", 1)
    assert periodic_commands.execute("publication", context).subject is None, "失敗を毎回渡せない"


@pytest.mark.parametrize(
    ("source", "age", "extra", "handoff"),
    [
        ("surplus-improvement", 3600, None, False),
        ("surplus-improvement", 2 * 3600, None, True),
        ("process-wi", 3600, None, True),
        ("surplus-improvement", 3600, "WIの行がない変更", True),
        ("surplus-improvement", 3600, "照会できないWI\n\nWI: 20990101-000000-001.md", True),
    ],
)
def test_surplus_improvements_wait_to_be_published_together(
    context: periodic_commands.Context,
    atk: _Atk,
    worktree: pathlib.Path,
    source: str,
    age: int,
    extra: str | None,
    handoff: bool,
) -> None:
    name = "20270101-000000-001.md"
    fields = f"target_repo: {REPO}\ntype: awi\nstate: adopted\npriority: low\nsource: {source}"
    write_wi(context.notes / "2027" / "01" / name, frontmatter=fields, body="# 改善")
    date = {"GIT_COMMITTER_DATE": f"@{int(context.now) - age}"}
    for message in filter(None, (f"改善\n\nWI: {name}", extra)):
        git(worktree, "commit", "--allow-empty", "-m", message, env=date)
    pending = context.directory.parent / "publications" / "app" / "pending.md"
    pending.parent.mkdir(parents=True)
    pending.write_text(f"公開先: app\n対象: {name}", encoding="utf-8")
    _publication(atk)
    result = periodic_commands.execute("publication", context)
    assert result.handoff is handoff, result.text
    assert ("公開の担当がいない" in result.text) is handoff
