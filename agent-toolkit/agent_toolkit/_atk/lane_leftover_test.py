"""終了済みの担当が残したCLIを、レーンの回収が止めてから作業ツリーを除くことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
from collections.abc import Iterator

import psutil
import pytest

from agent_toolkit._common import session_registry
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing import legacy_registry
from agent_toolkit._testing.lane_support import _create, _invoke, settle

pytestmark = pytest.mark.usefixtures("own_process_tree")

_WAIT = "import sys; sys.stdin.read()"
_FAKE_SERVICE = """
import os, subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-c", "import sys;sys.stdin.read()"], cwd=os.environ["LEFTOVER_CWD"], stdin=subprocess.PIPE
)
print(child.pid, flush=True)
sys.stdin.read()
child.kill()
child.wait()
"""


@pytest.fixture
def worktree(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> pathlib.Path:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    return pathlib.Path(record["worktree"])


@pytest.fixture
def service_child(tmp_path: pathlib.Path, worktree: pathlib.Path) -> Iterator[int]:
    """管理サービスの子として作業ツリーに残ったCLIのpidを返す。  pyfltr: allow-comment"""
    script = tmp_path / "service-root" / "agent_toolkit" / "_agents_server" / "service.py"
    script.parent.mkdir(parents=True)
    script.write_text(_FAKE_SERVICE, encoding="utf-8")
    service = subprocess.Popen(
        [sys.executable, str(script), str(tmp_path / "services"), "generation"],
        cwd=tmp_path,
        env={**os.environ, "LEFTOVER_CWD": str(worktree)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert service.stdout is not None
    try:
        yield int(service.stdout.readline())
    finally:
        service.communicate(input="", timeout=30)


@pytest.fixture
def executor(worktree: pathlib.Path) -> Iterator[subprocess.Popen[bytes]]:
    """作業ツリーで動く、管理サービスの子でないCLI。  pyfltr: allow-comment"""
    with subprocess.Popen([sys.executable, "-c", _WAIT], cwd=worktree, stdin=subprocess.PIPE) as process:
        try:
            yield process
        finally:
            process.kill()


def _exited() -> ProcessIdentity:
    with subprocess.Popen([sys.executable, "-c", _WAIT], stdin=subprocess.PIPE) as process:
        identity = ProcessIdentity.of(process.pid)
    assert identity is not None and not identity.exists()
    return identity


def _alive(pid: int) -> bool:
    return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE


def _publish(name: str, state: legacy_registry.PublicationState, cwd: pathlib.Path, *processes: ProcessIdentity) -> None:
    legacy_registry.publish(name, state=state, engine="claude", cwd=str(cwd), processes=processes)


@pytest.mark.parametrize("ended", ["released", "completed", "failed"])
def test_delete_stops_cli_left_by_ended_delegate_without_force(
    worktree: pathlib.Path, service_child: int, capsys: pytest.CaptureFixture[str], ended: str
) -> None:
    """所有の移った担当はstopで止まらず、回収のたびに`--force`が要った（2026-12-19）。  pyfltr: allow-comment"""
    state = legacy_registry.PublicationState
    _publish("ended-session", state.RESULT_FAILED if ended == "failed" else state.RESULT_COMPLETED, worktree, _exited())
    if ended == "released":
        legacy_registry.release("ended-session", reason="retention_expired")

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 0, stderr
    assert result["removed"] == ["lane-01"] and not worktree.exists()
    assert not _alive(service_child)


@pytest.mark.parametrize("flags", [(), ("--discard",)])
@pytest.mark.parametrize("state", ["PENDING_RUNNING", "RESULT_INTERRUPTED"])
def test_delete_keeps_cli_while_a_delegate_may_continue(
    worktree: pathlib.Path, service_child: int, capsys: pytest.CaptureFixture[str], state: str, flags: tuple[str, ...]
) -> None:
    owner = _exited() if state == "RESULT_INTERRUPTED" else session_registry.owner_process()
    assert owner is not None
    _publish("other-session", legacy_registry.PublicationState[state], worktree, owner)

    code, result, _stderr = _invoke(capsys, "delete", "--lane", "lane-01", *flags)

    assert code == 1 and result["retained"] and worktree.is_dir()
    assert _alive(service_child)


def test_delete_keeps_the_service_cli_of_a_running_delegate_registered_elsewhere(
    tmp_path: pathlib.Path, worktree: pathlib.Path, service_child: int, capsys: pytest.CaptureFixture[str]
) -> None:
    identity, owner = ProcessIdentity.of(service_child), session_registry.owner_process()
    assert identity is not None and owner is not None
    _publish("ended-session", legacy_registry.PublicationState.RESULT_COMPLETED, worktree, _exited())
    _publish("elsewhere-session", legacy_registry.PublicationState.PENDING_RUNNING, tmp_path, owner, identity)

    code, result, _stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    reason = result["retained"][0]["reason"]
    assert code == 1 and "elsewhere-session" in reason, reason
    assert worktree.is_dir() and _alive(service_child)


def test_delete_stops_cli_whose_service_is_gone(
    worktree: pathlib.Path, executor: subprocess.Popen[bytes], capsys: pytest.CaptureFixture[str]
) -> None:
    identity = ProcessIdentity.of(executor.pid)
    assert identity is not None
    _publish("ended-session", legacy_registry.PublicationState.RESULT_COMPLETED, worktree, _exited(), identity)

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 0, stderr
    assert result["removed"] == ["lane-01"] and not _alive(executor.pid)


def test_delete_names_the_delegate_that_uses_the_worktree_from_elsewhere(
    tmp_path: pathlib.Path, worktree: pathlib.Path, executor: subprocess.Popen[bytes], capsys: pytest.CaptureFixture[str]
) -> None:
    identity, owner = ProcessIdentity.of(executor.pid), session_registry.owner_process()
    assert identity is not None and owner is not None
    _publish("elsewhere-session", legacy_registry.PublicationState.PENDING_RUNNING, tmp_path, owner, identity)

    code, result, _stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    reason = result["retained"][0]["reason"]
    assert code == 1 and f"pid={executor.pid}（担当 session_id=elsewhere-session）" in reason, reason
    assert _alive(executor.pid)
