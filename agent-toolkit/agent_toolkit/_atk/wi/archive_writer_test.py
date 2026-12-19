import datetime
import os
from pathlib import Path
from typing import Any

import pytest

from agent_toolkit._atk.wi import archive, archive_writer, background_sync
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
_NOW = datetime.datetime(2026, 3, 31, tzinfo=datetime.UTC)
_NAME = "20260101-010101-001.md"
_PATH = "2026/01/" + _NAME
_MARKER = "wi-archive/enabled-v1"
_OLD = "---\ntype: awi\ntarget_repo: example/repo\nstate: adopted\n---\n本文\n"
_CLOSED = _OLD.replace("state:", "adopted_at: '2026-03-01T00:00:00Z'\nstate:")


def _clones(root: Path, files: dict[str, str]) -> tuple[Path, Path]:
    origin = init_bare_repository(root / "remote")
    first = init_repository(
        root / "first",
        initial_branch="main",
        origin=str(origin),
        files=files,
        commit_message="初期",
        env={**os.environ, "GIT_COMMITTER_DATE": "2026-02-20T01:02:03Z"},
    )
    run_git(first, "push", "-u", "origin", "main")
    second = root / "second"
    run_git(root, "clone", str(origin), str(second))
    return first, second


def test_shared_marker_and_completed_months(tmp_path: Path) -> None:
    old = "2026/02/20260201-010101-001.md"
    changed = _PATH.replace("001.md", "002.md")
    recent = _PATH.replace("001.md", "003.md")
    dirty = _PATH.replace("001.md", "004.md")
    held = _PATH.replace("001.md", "005.md")
    a, b = _clones(
        tmp_path,
        {
            _PATH: _CLOSED,
            old: _OLD.replace("adopted", "rejected"),
            changed: _OLD,
            recent: _CLOSED.replace("00:00:00", "00:00:01"),
            dirty: _OLD,
            held: _OLD.replace("adopted", "hold"),
        },
    )
    (a / _MARKER).parent.mkdir()
    (a / _MARKER).write_text("v1\n", encoding="utf-8")
    assert archive_writer.run(a, _NOW)
    assert (a / _PATH).exists()
    (a / changed).write_text(_OLD + "変更\n", encoding="utf-8")
    commit_all(a, "有効化")
    run_git(a, "push")
    (a / dirty).write_text(_OLD + "未保存\n", encoding="utf-8")
    assert archive_writer.run(a, _NOW)
    assert background_sync.run(b)
    items = records(b)
    assert set(items) == {_NAME, Path(old).name}
    assert items[_NAME].closed_at == "2026-03-01T00:00:00+00:00"
    assert items[Path(old).name].closed_at is None
    assert "同じパス" in items[Path(old).name].evidence
    assert archive.bodies(b, items)[_NAME] == _CLOSED
    assert git_output(b, "rev-list", "--count", "HEAD") == "4"
    assert not (b / _PATH).exists()
    assert not (b / old).exists()
    assert (a / dirty).read_text(encoding="utf-8").endswith("未保存\n")


@pytest.mark.parametrize("event", ["archive", "reopen", "reject", "stop"])
def test_race_before_or_after_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str) -> None:
    a, b = _clones(tmp_path, {_MARKER: "v1", _PATH: _CLOSED})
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
    first, second = _clones(tmp_path, {_MARKER: "v1", _PATH: _CLOSED})
    original = archive_writer._commit

    def edit(*args: Any) -> str:
        commit = original(*args)
        (first / _PATH).write_text(_CLOSED + "編集中", encoding="utf-8")
        return commit

    monkeypatch.setattr(archive_writer, "_commit", edit)
    assert not archive_writer.run(first, _NOW)
    assert background_sync.run(second)
    assert not records(second)
    assert (second / _PATH).read_text(encoding="utf-8") == _CLOSED
    assert (first / _PATH).read_text(encoding="utf-8") == _CLOSED + "編集中"
