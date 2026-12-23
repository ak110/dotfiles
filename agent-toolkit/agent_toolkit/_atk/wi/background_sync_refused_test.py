"""裏の同期のpushをremoteが拒否した後の送り直しを、実Gitの隔離したremoteで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import threading
import time
import types
from collections.abc import Callable

import pytest

from agent_toolkit._atk.wi import background_sync, sync
from agent_toolkit._common import network_retry
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import REAL_GIT_CPU, reject_pushes

pytestmark = REAL_GIT_CPU


@pytest.fixture(name="clones")
def _clones(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """remoteと、未送信のcommitを1件持つ複製を返す。  pyfltr: allow-comment"""
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), files={"wi.md": "base\n"}, commit_message="base"
    )
    git_repository.run_git(notes, "push", "--quiet", "--set-upstream", "origin", "main")
    (notes / "mine.md").write_text("mine\n", encoding="utf-8")
    git_repository.commit_all(notes, "mine")
    return remote, notes


@pytest.fixture(name="waits")
def _waits(clones: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """待ちの秒数を記録し、待つ間は再送待ちの状態で、他の同期を妨げないことを確かめる。  pyfltr: allow-comment"""
    _remote, notes = clones
    waited: list[float] = []

    def observe(seconds: float) -> None:
        waited.append(seconds)
        assert background_sync.read_status(notes)["state"] == "retry-pending"
        with background_sync.exclusive(notes, timeout=0), sync.repo_lock(notes, timeout=0):
            pass

    monkeypatch.setattr(background_sync, "time", types.SimpleNamespace(time=time.time, sleep=observe))
    return waited


def _before_each_push(monkeypatch: pytest.MonkeyPatch, action: Callable[[int], None]) -> list[int]:
    """裏の同期のpushの直前に、0から数えた番号を渡して`action`を呼ぶ。返すリストにはpushの番号を足す。  pyfltr: allow-comment"""
    pushes: list[int] = []
    original = background_sync.git.run

    def run(args, *positional, **kwargs):
        if args[0] == "push":
            pushes.append(len(pushes))
            action(pushes[-1])
        return original(args, *positional, **kwargs)

    monkeypatch.setattr(background_sync.git, "run", run)
    return pushes


def _advance(remote: pathlib.Path, work: pathlib.Path, name: str) -> None:
    """別の複製から`name`を足すcommitを1件pushする。  pyfltr: allow-comment"""
    git_repository.run_git(work.parent, "clone", "--quiet", str(remote), str(work))
    (work / name).write_text("peer\n", encoding="utf-8")
    git_repository.commit_all(work, name)
    git_repository.run_git(work, "push", "--quiet")


@pytest.mark.parametrize("retry_transient", [False, True], ids=["once", "worker"])
def test_push_is_resent_after_another_push_releases_the_ref_lock(
    clones: tuple[pathlib.Path, pathlib.Path], waits: list[float], monkeypatch: pytest.MonkeyPatch, retry_transient: bool
) -> None:
    """別のpushが参照をロック中の拒否は、文言が違うどのGitの版でも、待って送り直す。  pyfltr: allow-comment"""
    remote, notes = clones
    lock = remote / "refs" / "heads" / "main.lock"
    lock.touch()
    pushes = _before_each_push(monkeypatch, lambda number: lock.unlink() if number == 1 else None)

    assert background_sync.run(notes, retry_transient=retry_transient) is True

    assert pushes == [0, 1]
    assert waits == [2.0]
    assert background_sync.read_status(notes)["state"] == "synced"
    assert git_repository.git_output(remote, "show", "main:mine.md") == "mine"


@pytest.mark.parametrize(
    "reason",
    [
        "reference already exists",
        "incorrect old value provided",
        "failed to update ref",
        "cannot lock ref 'refs/heads/main': is at {new} but expected {old}",
    ],
)
def test_push_is_resent_for_every_wording_of_a_ref_conflict(
    clones: tuple[pathlib.Path, pathlib.Path], waits: list[float], reason: str
) -> None:
    remote, notes = clones
    log = reject_pushes(remote, reason)

    assert background_sync.run(notes) is True

    assert log.read_text(encoding="utf-8").split() == ["rejected", "accepted"]
    assert waits == [2.0]


def test_refused_push_that_the_remote_already_holds_is_not_resent(
    clones: tuple[pathlib.Path, pathlib.Path], waits: list[float]
) -> None:
    remote, notes = clones
    log = reject_pushes(remote, "cannot lock ref 'refs/heads/main': is at {new} but expected {old}", deliver=True)

    assert background_sync.run(notes) is True

    assert log.read_text(encoding="utf-8").split() == ["rejected"]
    assert waits == [2.0]


def test_upstream_advancing_before_every_push_keeps_every_update(
    clones: tuple[pathlib.Path, pathlib.Path], waits: list[float], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """続けて3回先を越されても、取り込んで送り直し、全ての更新を残す。  pyfltr: allow-comment"""
    remote, notes = clones

    def advance(number: int) -> None:
        if number < 3:
            _advance(remote, tmp_path / f"peer-{number}", f"peer-{number}.md")

    pushes = _before_each_push(monkeypatch, advance)

    assert background_sync.run(notes) is True

    assert pushes == [0, 1, 2, 3]
    assert waits == [2.0]
    names = git_repository.git_output(remote, "ls-tree", "--name-only", "main").splitlines()
    assert names == ["mine.md", "peer-0.md", "peer-1.md", "peer-2.md", "wi.md"]


@pytest.mark.parametrize("retry_transient", [False, True], ids=["once", "worker"])
def test_permanent_refusal_ends_as_failure_after_all_resends(
    clones: tuple[pathlib.Path, pathlib.Path],
    waits: list[float],
    capsys: pytest.CaptureFixture[str],
    retry_transient: bool,
) -> None:
    """保護ブランチなどの恒久的な拒否は、上限まで送り直した後に失敗として残し、次の操作で知らせる。  pyfltr: allow-comment"""
    remote, notes = clones
    log = reject_pushes(remote, "protected branch hook declined", times=99)

    assert background_sync.run(notes, retry_transient=retry_transient) is False

    assert log.read_text(encoding="utf-8").split() == ["rejected"] * 4
    assert waits == [2.0, 4.0, 8.0]
    assert background_sync.read_status(notes)["state"] == "failed"
    assert background_sync.warn_if_unhealthy(notes)
    assert "protected branch hook declined" in capsys.readouterr().err


@pytest.mark.parametrize(
    "reason", ["connect to backend: Connection refused", "The requested URL returned error: 503"], ids=["refused", "503"]
)
def test_refusal_caused_by_a_temporary_outage_is_resent_until_it_recovers(
    clones: tuple[pathlib.Path, pathlib.Path], waits: list[float], monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """remoteの中の通信の失敗による拒否は、間隔を空けた送り直しを使い切った後も、回復まで続ける。  pyfltr: allow-comment"""
    remote, notes = clones
    reject_pushes(remote, reason, times=99)
    observe = background_sync.time.sleep

    def recover_at_fifth_wait(seconds: float) -> None:
        observe(seconds)
        if len(waits) == 5:
            reject_pushes(remote, reason, times=0)

    monkeypatch.setattr(background_sync.time, "sleep", recover_at_fifth_wait)
    # Gitの起動の側にある通信の再試行は、間隔だけを縮める。  pyfltr: allow-comment
    retry = network_retry.retry_call
    monkeypatch.setattr(network_retry, "retry_call", lambda op, **kwargs: retry(op, initial_delay=0.001, **kwargs))

    assert background_sync.run(notes, retry_transient=True) is True

    assert waits == [2.0, 4.0, 8.0, 5.0, 10.0]
    assert git_repository.git_output(remote, "show", "main:mine.md") == "mine"


def test_stop_request_ends_the_wait_before_resending(
    clones: tuple[pathlib.Path, pathlib.Path], waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """定期の同期は、送り直しを待つ間の停止要求で、追加のpushをせずに終える。  pyfltr: allow-comment"""
    remote, notes = clones
    stop = threading.Event()
    (remote / "refs" / "heads" / "main.lock").touch()
    pushes = _before_each_push(monkeypatch, lambda _number: None)
    waited: list[float | None] = []

    def wait(timeout: float | None = None) -> bool:
        waited.append(timeout)
        stop.set()
        return True

    monkeypatch.setattr(stop, "wait", wait)
    token = background_sync.PERIODIC_STOP.set(stop)
    try:
        assert background_sync.run(notes) is None
    finally:
        background_sync.PERIODIC_STOP.reset(token)

    assert pushes == [0]
    assert 2.0 in waited and not waits
