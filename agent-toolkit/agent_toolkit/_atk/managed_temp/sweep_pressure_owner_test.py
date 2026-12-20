import datetime
import errno
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import resources, sweep, work_dir
from agent_toolkit._common import process_identity
from agent_toolkit._testing import managed_temp_support
from agent_toolkit._testing.git_repository import init_repository, run_git

pytestmark = pytest.mark.windows

_NOW = datetime.datetime.now(datetime.UTC)


def _age(area: pathlib.Path) -> None:
    stamp = (_NOW - datetime.timedelta(days=3)).timestamp()
    for item in [*area.rglob("*"), area]:
        os.utime(item, (stamp, stamp))


def _mark(directory: pathlib.Path, token: str, *, filename: str = sweep.WORK_OWNER_FILE) -> pathlib.Path:
    directory.mkdir(exist_ok=True)
    (directory / filename).write_text(token, encoding="ascii")
    (directory / "data.bin").write_bytes(b"x" * 4096)
    return directory


def _ended_owner(monkeypatch: pytest.MonkeyPatch) -> str:
    return managed_temp_support.ended_owner_token(monkeypatch)


@pytest.fixture(autouse=True)
def _low_space(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(sweep.MIN_FREE_RATIO_ENV, "0.10")
    monkeypatch.setattr(resources, "process_references", lambda: [])
    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=20))
    assert not managed_temp.sweep_managed_temp(now=_NOW, force=True, retry_trials=lambda _: []).failed
    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=8))


def test_work_dir_marks_given_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "work-dir-cli")
    work = managed_temp.resolve_session_temp("work-dir-cli") / "build-check"
    work.mkdir(mode=0o700)
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as consumer:
        try:
            assert work_dir.main([str(work), "--owner-pid", str(consumer.pid)]) == 0
            expected = sweep.owner_token(process_identity.ProcessIdentity.capture(psutil.Process(consumer.pid)))
            assert (work / sweep.WORK_OWNER_FILE).read_text(encoding="ascii") == expected
        finally:
            consumer.communicate()


def test_pressure_reclaims_ended_work_and_keeps_evidence(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dead = _ended_owner(monkeypatch)
    ended = managed_temp.resolve_session_temp("pressure-ended")
    (ended / sweep.OWNER_FILE).write_text(dead, encoding="ascii")
    work = _mark(ended / "build-check", dead)
    verification = _mark(ended / "pytest-verification-old", dead, filename=sweep.OWNER_FILE)
    kept = [
        _mark(ended / "quality-experiment", dead),
        _mark(ended / "atk-output-proof", dead),
        _mark(ended / "handoff-copy", dead),
    ]
    unmarked = ended / "evidence"
    unmarked.mkdir()
    (unmarked / "result.txt").write_text("保存する証拠", encoding="utf-8")
    for name in ("work-contract.md", "handoff.md"):
        (ended / name).write_text("保存する資料", encoding="utf-8")
        kept.append(ended / name)
    kept.append(unmarked)

    worktree_area = managed_temp.resolve_session_temp("pressure-worktree")
    (worktree_area / sweep.OWNER_FILE).write_text(dead, encoding="ascii")
    repo = init_repository(tmp_path / "repo", initial_branch="main", commit_message="base")
    worktree = worktree_area / "worktree"
    run_git(repo, "worktree", "add", "--detach", str(worktree))
    (worktree / "uncommitted.txt").write_text("保持する変更", encoding="utf-8")
    sibling = _mark(worktree_area / "sibling", dead)
    sibling_verification = _mark(worktree_area / "pytest-verification-sibling", dead, filename=sweep.OWNER_FILE)

    live = managed_temp.resolve_session_temp("pressure-live")
    live_work = _mark(live / "build-check", sweep.owner_token())
    for area in (ended, worktree_area, live):
        _age(area)

    result = managed_temp.sweep_managed_temp(now=_NOW)

    assert not result.failed
    removed = {work, verification, sibling, sibling_verification}
    assert removed <= set(result.deleted)
    assert all(not item.exists() for item in removed)
    assert all(item.exists() for item in kept)
    assert (worktree / "uncommitted.txt").is_file() and live_work.is_dir()
    assert result.pressure is not None and result.pressure.still_low
    reasons = {name: reason for name, _size, reason in result.pressure.top_retained}
    assert "worktree: 変更・固有コミットまたはロックを持つ登録済みworktree" in reasons[worktree_area.name]
    assert live.name not in reasons
    run_git(repo, "worktree", "remove", "--force", str(worktree))


def test_pressure_keeps_work_whose_owner_is_alive_or_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    area = managed_temp.resolve_session_temp("pressure-unknown")
    (area / sweep.OWNER_FILE).write_text(_ended_owner(monkeypatch), encoding="ascii")
    malformed = _mark(area / "malformed", "not-a-pid")
    unmarked = area / "copy"
    unmarked.mkdir()
    _age(area)

    result = managed_temp.sweep_managed_temp(now=_NOW)

    assert malformed.is_dir() and unmarked.is_dir()
    assert malformed not in result.deleted


def test_permission_failure_reason_names_owner(tmp_path: pathlib.Path) -> None:
    denied = tmp_path / "mariadb"
    denied.mkdir()
    metadata = denied.lstat()
    reason = sweep._failure_reason(PermissionError(errno.EACCES, "Permission denied", str(denied)))
    assert f"(uid={metadata.st_uid}, gid={metadata.st_gid})" in reason
    assert "uid=" not in sweep._failure_reason(OSError(errno.EIO, "I/O error", str(denied)))
