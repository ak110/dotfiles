"""`atk wi process-loop tell`の共有の受付を試験するprivate-notesの複製とスーパーバイザー。  pyfltr: allow-comment

ホストは、同じbareのremoteを共有するprivate-notesの複製で模す。
"""

from __future__ import annotations

import pathlib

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
    """`name`のホストのprivate-notes。共有のremoteの複製で、upstreamを持つ。  pyfltr: allow-comment"""
    origin = shared_remote(tmp_path)
    target = tmp_path / name / "private-notes"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        git_repository.run_git(tmp_path, "clone", "--quiet", str(origin), str(target))
    return target


def boxed(
    tmp_path: pathlib.Path, ops: sv.Operations, monkeypatch: pytest.MonkeyPatch
) -> tuple[sv.Supervisor, str, pathlib.Path]:
    """共有の受付を持つprivate-notesの複製でスーパーバイザーを起動する。点検ごとに受付を取得する。  pyfltr: allow-comment"""
    monkeypatch.setattr(supervisor_inbox, "MESSAGE_POLL_SECONDS", 0.0)
    notes = clone(tmp_path, "host")
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops, box=notes)
    supervisor.step(NOW, "gen-1")
    assert supervisor.state.orchestrator is not None
    return supervisor, supervisor.state.orchestrator, notes


def put(notes: pathlib.Path, text: str) -> str:
    """ユーザーの指示の伝言を共有の受付へ書いてpushし、伝言のIDを返す。  pyfltr: allow-comment"""
    posted = message_box.post(notes, {"text": text, "at": NOW})
    assert posted.pushed
    return f"msg-{posted.stem}"


class FakeBox:
    """共有の受付を置き換え、保存した伝言と配達の印を記録する。画面試験が実Gitを使わずに使う。  pyfltr: allow-comment"""

    def __init__(self, *, pushed: bool = True, has_remote: bool = True) -> None:
        self.posted: list[dict[str, object]] = []
        self.mark: message_box.Mark | None = None
        self.pushed = pushed
        self.has_remote = has_remote

    def post(self, _notes: pathlib.Path, record: dict[str, object], **_kwargs: object) -> message_box.Posted:
        self.posted.append(dict(record))
        return message_box.Posted(f"{len(self.posted)}-browser-1", pushed=self.pushed, has_remote=self.has_remote)

    def status(self, _notes: pathlib.Path, ident: str) -> message_box.Observation:
        index = int(message_box.stem_of(ident).split("-", 1)[0]) - 1
        record = self.posted[index]
        destination = record.get("to")
        return message_box.Observation(
            record,
            [self.mark] if self.mark is not None else [],
            destination if isinstance(destination, str) else None,
            [],
            confirmed=True,
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(message_box, "available", lambda _notes: True)
        monkeypatch.setattr(message_box, "post", self.post)
        monkeypatch.setattr(message_box, "status", self.status)
