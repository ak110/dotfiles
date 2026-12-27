from __future__ import annotations

import pathlib
from typing import Any

import pytest

from agent_toolkit._atk.loop import message_box, supervisor_inbox
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._testing import git_repository

NOW = 1_800_000_000.0


def shared_remote(tmp_path: pathlib.Path) -> pathlib.Path:
    origin = tmp_path / "notes-origin.git"
    if not origin.exists():
        git_repository.init_bare_repository(origin)
        seed = git_repository.init_repository(
            tmp_path / "notes-seed",
            initial_branch="main",
            origin=str(origin),
            files={".gitignore": "plans/.agent-toolkit-plan-create.lock\n"},
            commit_message="base",
        )
        git_repository.run_git(seed, "push", "-u", "origin", "main")
    return origin


def clone(tmp_path: pathlib.Path, name: str) -> pathlib.Path:
    origin = shared_remote(tmp_path)
    target = tmp_path / name / "private-notes"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        git_repository.run_git(tmp_path, "clone", "--quiet", str(origin), str(target))
    return target


def boxed(
    tmp_path: pathlib.Path, ops: sv.Operations, monkeypatch: pytest.MonkeyPatch
) -> tuple[sv.Supervisor, str, pathlib.Path]:
    monkeypatch.setattr(supervisor_inbox, "MESSAGE_POLL_SECONDS", 0.0)
    notes = clone(tmp_path, "host")
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops, box=notes)
    supervisor.step(NOW, "gen-1")
    assert supervisor.state.orchestrator is not None
    return supervisor, supervisor.state.orchestrator, notes


def put(notes: pathlib.Path, text: str) -> str:
    posted = message_box.post(notes, {"note": text, "at": NOW})
    assert posted.pushed
    return f"msg-{posted.stem}"


def put_former(notes: pathlib.Path, record: dict[str, Any], target: str | None = None) -> str:
    """前のバージョンのホストが受付へ書く形。 pyfltr: allow-comment(判断の理由)"""
    posted = message_box.post(notes, {"at": NOW, **record}, target=target)
    return f"msg-{posted.stem}"
