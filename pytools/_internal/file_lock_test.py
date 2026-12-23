import contextlib
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from pytools._internal import common, file_lock

# 別プロセスからロックを取得してマーカーファイルを作成する子プロセス用スクリプト。
_CHILD_SCRIPT = """
import pathlib
import sys

from pytools._internal import file_lock

lock_path = pathlib.Path(sys.argv[1])
marker = pathlib.Path(sys.argv[2])
with file_lock.exclusive_file_lock(lock_path):
    marker.write_text("acquired", encoding="utf-8")
"""

# 子プロセスがロック待ちで滞留していることを確認する観測時間（秒）。
_BLOCKED_OBSERVATION_SEC = 0.5
# ロック解放後に子プロセスの完了を待つ上限（秒）。
_CHILD_COMPLETION_TIMEOUT_SEC = 30.0


class TestExclusiveFileLock:
    """`exclusive_file_lock`の契約を検証する。"""

    def test_creates_lock_file_and_allows_reacquisition(self, tmp_path: Path):
        """コンテキスト内でロックファイルが作成され、終了後に再取得できること。"""
        lock_path = tmp_path / "nested" / "index.json.lock"

        with file_lock.exclusive_file_lock(lock_path):
            assert lock_path.is_file()

        with file_lock.exclusive_file_lock(lock_path):
            assert lock_path.is_file()

    def test_releases_lock_after_exception(self, tmp_path: Path):
        """コンテキスト内の例外発生後もロックが解放されること。"""
        lock_path = tmp_path / "index.json.lock"

        with pytest.raises(RuntimeError, match="想定内の失敗"), file_lock.exclusive_file_lock(lock_path):
            raise RuntimeError("想定内の失敗")

        with file_lock.exclusive_file_lock(lock_path):
            assert lock_path.is_file()

    def test_blocks_other_process_until_released(self, tmp_path: Path):
        lock_path = tmp_path / "index.json.lock"
        marker = tmp_path / "marker.txt"

        env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))

        with contextlib.ExitStack() as resources:
            # 先にロックを保持してから子プロセスを起動し、取得順序を確定させる。
            with file_lock.exclusive_file_lock(lock_path):
                proc = resources.enter_context(
                    common.process_scope(
                        [sys.executable, "-c", _CHILD_SCRIPT, str(lock_path), str(marker)],
                        env=env,
                    )
                )
                # 子プロセスがロック待ちで完了しないこと（進入できれば`wait`が即座に返る）。
                with pytest.raises(subprocess.TimeoutExpired):
                    proc.wait(timeout=_BLOCKED_OBSERVATION_SEC)
                assert not marker.exists()
            assert proc.wait(timeout=_CHILD_COMPLETION_TIMEOUT_SEC) == 0

        assert marker.read_text(encoding="utf-8") == "acquired"


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="`msvcrt.locking`の待つ指定は1秒ごとにしか試し直さない")
def test_waiter_polls_without_the_waiting_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert sys.platform == "win32"
    lock_path = tmp_path / "lock"
    acquired, retried = threading.Event(), threading.Event()
    refusals: list[int] = []
    locking = file_lock.msvcrt.locking

    def observe(descriptor: int, mode: int, size: int) -> None:
        try:
            locking(descriptor, mode, size)
        except OSError:
            refusals.append(mode)
            if len(refusals) == 2:
                retried.set()
            raise

    def wait() -> None:
        with file_lock.exclusive_file_lock(lock_path):
            acquired.set()

    monkeypatch.setattr(file_lock.msvcrt, "locking", observe)
    with file_lock.exclusive_file_lock(lock_path):
        waiter = threading.Thread(target=wait)
        waiter.start()
        retried.wait()
        assert not acquired.is_set()
    waiter.join()
    assert acquired.is_set()
    assert set(refusals) == {file_lock.msvcrt.LK_NBLCK}
