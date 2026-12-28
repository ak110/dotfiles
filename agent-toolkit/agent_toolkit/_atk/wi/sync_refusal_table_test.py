"""`atk serve`の定期の同期は裏の同期と同じプロセスを始めるだけなので、`worker`で確かめる。
新しい送信の操作は`_OPERATIONS`へ足す。 pyfltr: allow-comment(判断の理由)
"""

import pathlib
import subprocess
import time
import types
from collections.abc import Callable

import pytest

from agent_toolkit._atk import git_sync, publisher
from agent_toolkit._atk.wi import background_sync, sync
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import REAL_GIT_CPU, UPSTREAM, reject_pushes

pytestmark = REAL_GIT_CPU
_MINE = "mine.json"


def _save(notes: pathlib.Path) -> None:
    (notes / _MINE).write_text("mine\n", encoding="utf-8")
    with git_sync.repo_lock(notes):
        sync.commit_and_push(notes, "mine", [_MINE])


def _save_guarded(notes: pathlib.Path) -> None:
    (notes / _MINE).write_text("mine\n", encoding="utf-8")
    with git_sync.repo_lock(notes):
        sync.commit_guarded(notes, "mine", [_MINE], lambda: None)


def _claim(notes: pathlib.Path) -> None:
    (notes / _MINE).write_text("mine\n", encoding="utf-8")
    with git_sync.repo_lock(notes):
        sync.commit_and_push(notes, "mine", [_MINE], exclusive_claim=True)


def _set_publisher(notes: pathlib.Path) -> None:
    with git_sync.repo_lock(notes):
        publisher._send(notes, UPSTREAM, notes / _MINE, None, publisher.Publisher("pc", "user", "Linux"))


def _worker(notes: pathlib.Path) -> None:
    (notes / _MINE).write_text("mine\n", encoding="utf-8")
    git_repository.commit_all(notes, "mine")
    if not background_sync.run(notes):
        raise subprocess.CalledProcessError(1, "push")


_OPERATIONS: dict[str, Callable[[pathlib.Path], None]] = {
    "save": _save,
    "guarded": _save_guarded,
    "publisher": _set_publisher,
    "worker": _worker,
    "claim": _claim,
}


@pytest.mark.parametrize("operation", _OPERATIONS)
@pytest.mark.parametrize(
    ("failure", "waits", "delivered"),
    [
        ("locked", [2.0], True),
        ("held", [], True),
        ("advanced", [], True),
        ("permanent", [2.0, 4.0, 8.0], False),
        ("lost", [], False),
    ],
)
def test_every_sending_operation_follows_the_same_rule(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, operation: str, failure: str, waits: list[float], delivered: bool
) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), files={"base.md": "base\n"}, commit_message="base"
    )
    git_repository.run_git(notes, "push", "--quiet", "--set-upstream", "origin", "main")
    base = git_repository.git_output(notes, "rev-parse", "HEAD")
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(peer))
    (peer / "peer.md").write_text("peer\n", encoding="utf-8")
    advanced = git_repository.commit_all(peer, "peer")
    git_repository.run_git(peer, "push", "--quiet", "origin", "HEAD:refs/heads/peer")
    if failure == "locked":
        reject_pushes(remote, "reference already exists")
    elif failure == "held":
        reject_pushes(remote, "cannot lock ref 'refs/heads/main': is at {new} but expected {old}", deliver=True)
    elif failure == "advanced":
        reject_pushes(remote, "failed to update ref", advance_to=advanced)
    elif failure == "permanent":
        reject_pushes(remote, "protected branch hook declined", times=99)
    else:
        git_repository.run_git(notes, "config", "remote.origin.pushurl", str(tmp_path / "missing.git"))
    waited: list[float] = []
    clock = types.SimpleNamespace(time=time.time, sleep=waited.append)
    monkeypatch.setattr(git_sync, "time", clock)
    monkeypatch.setattr(background_sync, "time", clock)

    if operation == "claim":
        if failure == "held":
            _claim(notes)
            assert _MINE in git_repository.git_output(remote, "ls-tree", "--name-only", "main").splitlines()
            return
        # 着手は、拒否の後に根拠を確かめ直せないため送り直さない。 pyfltr: allow-comment(判断の理由)
        with pytest.raises(subprocess.CalledProcessError):
            _claim(notes)
        assert waited == []
        assert (git_repository.git_output(notes, "rev-parse", "HEAD") == base) == (failure != "lost")
        return
    if not delivered:
        with pytest.raises(subprocess.CalledProcessError):
            _OPERATIONS[operation](notes)
    else:
        _OPERATIONS[operation](notes)
    assert waited == waits
    names = git_repository.git_output(remote, "ls-tree", "--name-only", "main").splitlines()
    assert (_MINE in names) == delivered
    assert ("peer.md" in names) == (failure == "advanced")
