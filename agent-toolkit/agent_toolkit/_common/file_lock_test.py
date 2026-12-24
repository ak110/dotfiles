"""`file_lock`モジュールの単体テスト。

POSIX/NT両分岐のロック取得・解放、`rotate_if_needed`のローテーション動作を検証する。
OS別ロック実装は実行環境のOSと一致する側のみ`pytest.mark.skipif`で有効化し、実際のロックAPI経由で検証する。
"""

import errno
import multiprocessing
import pathlib
import sys
import threading

import pytest

from agent_toolkit._common import file_lock as _file_lock
from agent_toolkit._testing import git_repository


def _append_record(path_text: str, record: str, max_bytes: int) -> None:
    _file_lock.locked_rotate_and_append(pathlib.Path(path_text), record + "\n", max_bytes)


class TestLockedRotateAndAppend:
    """排他付きローテーションと追記の不可分性を検証する。"""

    def test_concurrent_writers_preserve_all_records_at_rotation_boundary(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "parallel.log"
        max_bytes = 1_000
        path.write_text("x" * (max_bytes + 1), encoding="utf-8")
        records = [f"record-{index}" for index in range(8)]
        context = multiprocessing.get_context("spawn")
        processes = [context.Process(target=_append_record, args=(str(path), record, max_bytes)) for record in records]

        for process in processes:
            process.start()
        for process in processes:
            process.join()
            assert process.exitcode == 0

        assert set(path.read_text(encoding="utf-8").splitlines()) == set(records)
        assert path.with_suffix(".log.1").read_text(encoding="utf-8") == "x" * (max_bytes + 1)


class TestEnsurePlanLockIgnored:
    """計画保存先リポジトリの管理ロック除外を検証する。"""

    @staticmethod
    def _exclude_path(repository: pathlib.Path) -> pathlib.Path:
        return repository / ".git" / "info" / "exclude"

    def test_preserves_existing_content_and_ignores_all_plan_locks(self, tmp_path: pathlib.Path) -> None:
        """既存内容を保持し、root直下と年月階層のロックを版管理の対象外で除外する。"""
        git_repository.init_repository(tmp_path)
        exclude = self._exclude_path(tmp_path)
        exclude.write_bytes(b"existing-pattern")
        root_lock = tmp_path / "plans" / ".agent-toolkit-plan-create.lock"
        nested_lock = tmp_path / "plans" / "2026" / "09" / "sample.plan-review.tsv.lock"

        assert _file_lock.ensure_plan_lock_ignored(root_lock)
        assert not _file_lock.ensure_plan_lock_ignored(nested_lock)

        assert exclude.read_bytes() == b"existing-pattern\n/plans/**/*.lock\n"
        assert not (tmp_path / ".gitignore").exists()
        root_lock.parent.mkdir(parents=True)
        nested_lock.parent.mkdir(parents=True)
        root_lock.touch()
        nested_lock.touch()
        assert git_repository.git_output(tmp_path, "check-ignore", str(root_lock.relative_to(tmp_path))).strip() == str(
            root_lock.relative_to(tmp_path)
        )
        assert git_repository.git_output(tmp_path, "check-ignore", str(nested_lock.relative_to(tmp_path))).strip() == str(
            nested_lock.relative_to(tmp_path)
        )
        assert not git_repository.git_output(tmp_path, "status", "--porcelain")

    def test_keeps_existing_gitignore_untouched(self, tmp_path: pathlib.Path) -> None:
        git_repository.init_repository(tmp_path)
        gitignore = tmp_path / ".gitignore"
        recorded = b"existing-pattern\n*.lock\n/plans/**/*.lock\n"
        gitignore.write_bytes(recorded)

        assert _file_lock.ensure_plan_lock_ignored(tmp_path / "plans" / ".agent-toolkit-plan-create.lock")

        assert gitignore.read_bytes() == recorded
        pattern = _file_lock.PLAN_LOCK_IGNORE_PATTERN.encode("utf-8")
        assert self._exclude_path(tmp_path).read_bytes().splitlines().count(pattern) == 1

    def test_writes_shared_exclude_from_a_worktree(self, tmp_path: pathlib.Path) -> None:
        repository = tmp_path / "repository"
        repository.mkdir()
        git_repository.init_repository(repository)
        git_repository.git_output(repository, "config", "user.email", "test@example.com")
        git_repository.git_output(repository, "config", "user.name", "test")
        (repository / "queue.md").write_text("initial\n", encoding="utf-8")
        git_repository.git_output(repository, "add", "queue.md")
        git_repository.git_output(repository, "commit", "-qm", "initial")
        worktree = tmp_path / "worktree"
        git_repository.git_output(repository, "worktree", "add", "-q", str(worktree))
        lock = worktree / "plans" / ".agent-toolkit-plan-create.lock"

        assert _file_lock.ensure_plan_lock_ignored(lock)

        pattern = _file_lock.PLAN_LOCK_IGNORE_PATTERN.encode("utf-8")
        assert self._exclude_path(repository).read_bytes().splitlines().count(pattern) == 1
        lock.parent.mkdir(parents=True)
        lock.touch()
        assert not git_repository.git_output(worktree, "status", "--porcelain")
        assert not _file_lock.ensure_plan_lock_ignored(lock)

    @pytest.mark.parametrize(
        "content",
        [
            b"",
            b"existing-pattern\n",
            b"existing-pattern\n*.lock\n",
            b"existing-pattern\n/plans/**/*.lock\n",
            b"existing-pattern\n*.lock\n/plans/**/*.lock\n",
        ],
    )
    def test_exclude_content_is_idempotent(self, tmp_path: pathlib.Path, content: bytes) -> None:
        git_repository.init_repository(tmp_path)
        exclude = self._exclude_path(tmp_path)
        exclude.write_bytes(content)
        lock = tmp_path / "plans" / ".agent-toolkit-plan-create.lock"
        pattern = _file_lock.PLAN_LOCK_IGNORE_PATTERN.encode("utf-8")

        _file_lock.ensure_plan_lock_ignored(lock)
        updated = exclude.read_bytes()

        assert updated.splitlines().count(pattern) == 1
        assert all(line in updated.splitlines() for line in content.splitlines())
        assert not _file_lock.ensure_plan_lock_ignored(lock)
        assert exclude.read_bytes() == updated

    def test_does_not_modify_repository_for_lock_outside_plans(self, tmp_path: pathlib.Path) -> None:
        """`plans/`外の一般ロックでは除外設定も`.gitignore`も変更しない。"""
        git_repository.init_repository(tmp_path)
        exclude = self._exclude_path(tmp_path)
        recorded = exclude.read_bytes()

        assert not _file_lock.ensure_plan_lock_ignored(tmp_path / "state" / "session.lock")

        assert exclude.read_bytes() == recorded
        assert not (tmp_path / ".gitignore").exists()


@pytest.mark.parametrize(
    ("content", "max_bytes", "previous", "expected_rotated"),
    [
        ("0123456789", 5, None, "0123456789"),
        ("new-content-long-enough", 1, "old", "new-content-long-enough"),
        ("short", 1_000, None, None),
    ],
    ids=["rotates-over-limit", "overwrites-existing-generation", "keeps-within-limit"],
)
def test_rotate_if_needed(
    tmp_path: pathlib.Path, content: str, max_bytes: int, previous: str | None, expected_rotated: str | None
) -> None:
    path = tmp_path / "sample.log"
    path.write_text(content, encoding="utf-8")
    rotated = tmp_path / "sample.log.1"
    if previous is not None:
        rotated.write_text(previous, encoding="utf-8")

    _file_lock.rotate_if_needed(path, max_bytes=max_bytes)

    if expected_rotated is None:
        assert path.read_text(encoding="utf-8") == content
        assert not rotated.exists()
    else:
        assert rotated.read_text(encoding="utf-8") == expected_rotated
        assert not path.exists()


def test_rotate_if_needed_ignores_missing_file_and_rejects_multi_generation(tmp_path: pathlib.Path) -> None:
    missing = tmp_path / "missing.log"
    _file_lock.rotate_if_needed(missing, max_bytes=1)
    assert not missing.exists()
    path = tmp_path / "sample.log"
    path.write_text("x", encoding="utf-8")
    with pytest.raises(NotImplementedError):
        _file_lock.rotate_if_needed(path, max_bytes=0, generations=2)


class _FakeClock:
    """実時間を進めずに待機の経過を再現する差し替え用の時計。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        """指定秒だけ時刻を進め、待機した秒数を記録する。"""
        self.slept.append(seconds)
        self.now += seconds


class TestAcquireWithDeadline:
    """取得できない状態が続く場合に待機が有限時間で終わることを検証する。"""

    def test_timeout_raises_oserror_with_target_elapsed_and_errno(self) -> None:
        clock = _FakeClock()

        def _always_fails() -> None:
            raise OSError(errno.EACCES, "Permission denied")

        with pytest.raises(OSError) as excinfo:
            _file_lock.acquire_with_deadline(
                _always_fails,
                timeout=1.0,
                poll_interval=0.25,
                target="/tmp/example.lock",
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )

        message = str(excinfo.value)
        assert excinfo.value.errno == errno.EACCES
        assert "/tmp/example.lock" in message
        assert "elapsed=1.0s" in message
        assert clock.slept == [0.25, 0.25, 0.25, 0.25]

    def test_returns_after_transient_failures(self) -> None:
        clock = _FakeClock()
        attempts: list[None] = []

        def _succeeds_on_third() -> None:
            attempts.append(None)
            if len(attempts) < 3:
                raise OSError("locked")

        _file_lock.acquire_with_deadline(
            _succeeds_on_third,
            timeout=1.0,
            poll_interval=0.25,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )

        assert len(attempts) == 3
        assert clock.slept == [0.25, 0.25]


def test_lock_target_returns_file_path(tmp_path: pathlib.Path) -> None:
    """ファイルハンドルからロック対象のパスを返す。"""
    path = tmp_path / "lock"
    with open(path, "a+", encoding="utf-8") as fh:
        assert _file_lock.lock_target(fh) == str(path)


def test_nonblocking_raises_when_already_locked(tmp_path: pathlib.Path) -> None:
    """選択されたOS別実装が既存ロックへの非ブロッキング取得を拒否する。"""
    path = tmp_path / "lock"
    with open(path, "a+", encoding="utf-8") as fh1, open(path, "a+", encoding="utf-8") as fh2:
        _file_lock.acquire_lock(fh1)
        try:
            with pytest.raises(OSError):
                _file_lock.acquire_lock(fh2, blocking=False)
        finally:
            _file_lock.release_lock(fh1)


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="`msvcrt.locking`の待つ指定は1秒ごとにしか試し直さない")
def test_waiter_polls_without_the_waiting_mode(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert sys.platform == "win32"
    lock_path = tmp_path / "lock"
    acquired, retried = threading.Event(), threading.Event()
    refusals: list[int] = []
    locking = _file_lock.msvcrt.locking

    def observe(descriptor: int, mode: int, size: int) -> None:
        try:
            locking(descriptor, mode, size)
        except OSError:
            refusals.append(mode)
            if len(refusals) == 2:
                retried.set()
            raise

    def wait() -> None:
        with lock_path.open("a+", encoding="utf-8") as handle:
            _file_lock.acquire_lock(handle)
            _file_lock.release_lock(handle)
            acquired.set()

    monkeypatch.setattr(_file_lock.msvcrt, "locking", observe)
    with lock_path.open("a+", encoding="utf-8") as held:
        _file_lock.acquire_lock(held)
        waiter = threading.Thread(target=wait)
        waiter.start()
        retried.wait()
        assert not acquired.is_set()
        _file_lock.release_lock(held)
    waiter.join()
    assert acquired.is_set()
    assert set(refusals) == {_file_lock.msvcrt.LK_NBLCK}
