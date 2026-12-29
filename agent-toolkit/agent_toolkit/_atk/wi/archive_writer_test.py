import datetime
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._atk import detached_commit
from agent_toolkit._atk.wi import archive, archive_writer, background_sync, entries
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_archive import records
from agent_toolkit._git import command as git
from agent_toolkit._testing.git_repository import (
    commit_all,
    git_output,
    init_bare_repository,
    init_repository,
    run_git,
)
from agent_toolkit._testing.git_repository import leaf_git_commands as leaf_git_commands

pytestmark = pytest.mark.usefixtures("leaf_git_commands")
_BEFORE_START = datetime.datetime(2027, 1, 2, 23, 59, 59, tzinfo=datetime.UTC)
_NOW = datetime.datetime(2027, 1, 3, tzinfo=datetime.UTC)
_NAME = "20260101-010101-001.md"
_PATH = "2026/01/" + _NAME
_OLD = "---\ntype: awi\ntarget_repo: example/repo\nstate: adopted\n---\n本文\n"
_CLOSED = _OLD.replace("state:", "adopted_at: '2026-12-01T00:00:00Z'\nstate:")


def _clones(root: Path, files: dict[str, str]) -> tuple[Path, Path]:
    origin = init_bare_repository(root / "remote")
    first = init_repository(
        root / "first",
        initial_branch="main",
        origin=str(origin),
        files=files,
        commit_message="初期",
        env={**os.environ, "GIT_COMMITTER_DATE": "2026-11-20T01:02:03Z"},
    )
    run_git(first, "push", "-u", "origin", "main")
    second = root / "second"
    run_git(root, "clone", str(origin), str(second))
    return first, second


def test_start_date_and_completed_months(tmp_path: Path) -> None:
    old = "2026/02/20260201-010101-001.md"
    changed = _PATH.replace("001.md", "002.md")
    recent = _PATH.replace("001.md", "003.md")
    dirty = _PATH.replace("001.md", "004.md")
    held = _PATH.replace("001.md", "005.md")
    unconfirmed = _PATH.replace("001.md", "006.md")
    a, b = _clones(
        tmp_path,
        {
            _PATH: _CLOSED,
            old: _OLD.replace("adopted", "rejected"),
            changed: _OLD,
            recent: _CLOSED.replace("2026-12-01T00:00:00Z", "2026-12-04T00:00:01Z"),
            dirty: _OLD,
            held: _OLD.replace("adopted", "hold"),
            unconfirmed: _CLOSED.replace("---\n", "---\nunconfirmed_reply: true\n", 1),
        },
    )
    assert archive_writer.run(a, _BEFORE_START)
    assert (a / _PATH).exists()
    (a / changed).write_text(_OLD + "変更\n", encoding="utf-8")
    commit_all(a, "更新")
    run_git(a, "push")
    (a / dirty).write_text(_OLD + "未保存\n", encoding="utf-8")
    assert archive_writer.run(a, _NOW)
    assert background_sync.run(b)
    items = records(b)
    assert set(items) == {_NAME, Path(old).name}
    assert items[_NAME].closed_at == "2026-12-01T00:00:00+00:00"
    assert items[Path(old).name].closed_at is None
    assert "同じパス" in items[Path(old).name].evidence
    assert archive.bodies(b, items)[_NAME] == _CLOSED
    assert git_output(b, "rev-list", "--count", "HEAD") == "4"
    assert not (b / _PATH).exists()
    assert not (b / old).exists()
    assert (b / unconfirmed).exists()
    assert (a / dirty).read_text(encoding="utf-8").endswith("未保存\n")


def test_shallow_clones_unshallow_on_archive_and_read(tmp_path: Path) -> None:
    old_name = "20260201-010101-001.md"
    old_path = "2026/02/" + old_name
    old_body = _OLD.replace("adopted", "rejected")
    active = "2026/12/20261220-010101-001.md"
    origin = init_bare_repository(tmp_path / "remote")
    seed = init_repository(
        tmp_path / "seed",
        initial_branch="main",
        origin=str(origin),
        files={_PATH: _CLOSED, old_path: old_body},
        commit_message="初期",
        env={**os.environ, "GIT_COMMITTER_DATE": "2026-11-20T01:02:03Z"},
    )
    run_git(seed, "push", "-u", "origin", "main")
    (seed / active).parent.mkdir(parents=True)
    (seed / active).write_text(_OLD.replace("adopted", "inbox"), encoding="utf-8")
    run_git(seed, "add", active)
    run_git(
        seed,
        "commit",
        "-m",
        "新規投入",
        env={**os.environ, "GIT_COMMITTER_DATE": "2027-01-02T01:02:03Z"},
    )
    run_git(seed, "push")

    origin_uri = origin.as_uri()
    writer = tmp_path / "shallow-writer"
    run_git(tmp_path, "clone", "--depth=1", origin_uri, str(writer))
    assert git_output(writer, "rev-parse", "--is-shallow-repository") == "true"

    missing_uri = (tmp_path / "missing-remote").as_uri()
    run_git(writer, "remote", "set-url", "origin", missing_uri)
    with pytest.raises(ActionableError) as writer_err:
        archive_writer.run(writer, _NOW)
    assert "git fetch --unshallow" in (writer_err.value.next_action or "")

    run_git(writer, "remote", "set-url", "origin", origin_uri)
    assert archive_writer.run(writer, _NOW)
    assert git_output(writer, "rev-parse", "--is-shallow-repository") == "false"
    assert set(records(writer)) == {_NAME, old_name}

    reader = tmp_path / "shallow-reader"
    run_git(tmp_path, "clone", "--depth=1", origin_uri, str(reader))
    assert git_output(reader, "rev-parse", "--is-shallow-repository") == "true"

    run_git(reader, "remote", "set-url", "origin", missing_uri)
    with pytest.raises(ActionableError) as reader_err:
        entries.read_named_entries(reader, [(_NAME, _NAME)], target_repo=None)
    assert "git fetch --unshallow" in (reader_err.value.next_action or "")

    run_git(reader, "remote", "set-url", "origin", origin_uri)
    found, missing = entries.read_named_entries(reader, [(_NAME, _NAME), (old_name, old_name)], target_repo=None)
    assert not missing
    assert {path.name: text for path, _, text, _, _ in found} == {_NAME: _CLOSED, old_name: old_body}
    assert git_output(reader, "rev-parse", "--is-shallow-repository") == "false"


@pytest.mark.parametrize("event", ["archive", "reopen", "reject", "stop"])
def test_race_before_or_after_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str) -> None:
    a, b = _clones(tmp_path, {_PATH: _CLOSED})
    original = git.run
    reopened = _OLD.replace("adopted", "inbox")
    intercepted = False

    def run(args: list[str], *pos: Any, **kwargs: Any) -> Any:
        nonlocal intercepted
        if args[0] == "push" and not intercepted:
            intercepted = True
            if event == "reopen":
                (b / _PATH).write_text(reopened, encoding="utf-8")
                commit_all(b, "再開")
                run_git(b, "push")
            elif event == "archive":
                assert archive_writer.run(b, _NOW)
            elif event == "reject":
                return original(["push", "--", str(tmp_path / "missing"), args[-1]], *pos, **kwargs)
            elif event == "stop":
                assert original(args, *pos, **kwargs).returncode == 0
                raise InterruptedError
        return original(args, *pos, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(git, "run", run)
        if event == "stop":
            with pytest.raises(InterruptedError):
                archive_writer.run(a, _NOW)
        else:
            archive_writer.run(a, _NOW)
    assert intercepted
    assert background_sync.run(a)
    assert archive_writer.run(a, _NOW)
    assert background_sync.run(b)
    for clone in (a, b):
        if event == "reopen":
            assert not records(clone)
            assert (clone / _PATH).read_text(encoding="utf-8") == reopened
        else:
            assert not (clone / _PATH).exists()
            assert archive.bodies(clone, records(clone)) == {_NAME: _CLOSED}


def test_edit_during_preparation_cancels_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _clones(tmp_path, {_PATH: _CLOSED})
    original = detached_commit.create

    def edit(*args: Any) -> str:
        commit = original(*args)
        (first / _PATH).write_text(_CLOSED + "編集中", encoding="utf-8")
        return commit

    monkeypatch.setattr(detached_commit, "create", edit)
    assert not archive_writer.run(first, _NOW)
    assert background_sync.run(second)
    assert not records(second)
    assert (second / _PATH).read_text(encoding="utf-8") == _CLOSED
    assert (first / _PATH).read_text(encoding="utf-8") == _CLOSED + "編集中"


@pytest.mark.parametrize("failed", [False, True])
def test_periodic_worker_records_archive_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: bool) -> None:
    notes, _ = _clones(tmp_path, {_PATH: _CLOSED})
    clock = SimpleNamespace(
        UTC=datetime.UTC, datetime=SimpleNamespace(now=lambda tz: _NOW.astimezone(tz)), timedelta=datetime.timedelta
    )
    monkeypatch.setattr(archive_writer, "datetime", clock)

    def fail(_notes: Path, _now: datetime.datetime) -> bool:
        raise OSError("archive unavailable")

    if failed:
        monkeypatch.setattr(archive_writer, "run", fail)
    assert background_sync._main([str(notes), "--periodic"]) == 0
    assert archive_writer.due(notes)
    assert background_sync._main([str(notes), "--periodic", "--archive"]) == 0
    assert not archive_writer.due(notes)
    assert archive_writer.failure_today(notes) == ("OSError: archive unavailable" if failed else None)
    assert set(records(notes)) == (set() if failed else {_NAME})
