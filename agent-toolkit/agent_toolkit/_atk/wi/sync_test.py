import concurrent.futures
import pathlib
import threading

import filelock
import pytest

from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._testing.user_directories import replace_user_directories
from agent_toolkit._testing.wi_sync_support import _remote_sync as _remote_sync


def test_run_git_suppresses_success_output(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    _wi_sync.run_git(["init", "--initial-branch=main"], tmp_path)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


class TestRepoLock:
    """`repo_lock`のプロセス間排他動作を検証する。"""

    @pytest.fixture(autouse=True)
    def _isolate_lock_dir(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """ロックファイル配置先を実環境の`user_state_dir`から隔離する。"""
        replace_user_directories(monkeypatch, state=tmp_path / "state")

    def test_lock_excludes_second_holder_until_released(self, tmp_path: pathlib.Path) -> None:
        """保持中は別インスタンスの取得が失敗し、解放後は成功する。

        明示のtimeoutとコンストラクタのtimeoutの両方で確かめる。  pyfltr: allow-comment
        """
        target = tmp_path / "private-notes"
        target.mkdir()
        with _wi_sync.repo_lock(target):
            with pytest.raises(filelock.Timeout):
                _wi_sync.repo_lock(target).acquire(timeout=0.2)
            with pytest.raises(filelock.Timeout), _wi_sync.repo_lock(target, timeout=0.2):
                pass
        with _wi_sync.repo_lock(target) as lock:
            assert lock.is_locked

    def test_concurrent_transactions_are_serialized(self, tmp_path: pathlib.Path) -> None:
        """2スレッドが同時に`repo_lock`を取得しても、臨界区間が直列化されること。"""
        target = tmp_path / "private-notes"
        target.mkdir()
        contended = threading.Event()

        def keep_waiting() -> bool:
            contended.set()
            return False

        def acquire() -> bool:
            with _wi_sync.repo_lock(target).acquire(cancel_check=keep_waiting) as lock:
                return lock.is_locked

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            with _wi_sync.repo_lock(target):
                other = pool.submit(acquire)
                assert contended.wait()
                assert not other.done()
            assert other.result()


class TestAssertRepoLockHeld:
    def test_pull_raises_runtime_error_when_lock_not_held(self, tmp_path: pathlib.Path) -> None:
        with pytest.raises(RuntimeError, match="不変条件違反"):
            _wi_sync.pull(tmp_path)  # noqa: SLF001

    def test_commit_and_push_raises_runtime_error_when_lock_not_held(self, tmp_path: pathlib.Path) -> None:
        with pytest.raises(RuntimeError, match="不変条件違反"):
            _wi_sync.commit_and_push(tmp_path, "chore: test", ["inbox"])  # noqa: SLF001
