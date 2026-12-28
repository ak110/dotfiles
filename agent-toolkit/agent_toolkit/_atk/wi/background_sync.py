from __future__ import annotations

import contextlib
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Generator

import filelock

from agent_toolkit._atk import detached_commit, git_sync, git_sync_diagnostics, notes_merge, outcome, sync_record
from agent_toolkit._atk.wi import restore, sync
from agent_toolkit._common import display_time, module_launch, process_tree
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.windows_job import start_detached_process
from agent_toolkit._git import command as git

_INITIAL_RETRY_SECONDS = 5.0
_MAX_RETRY_SECONDS = 300.0
_RETRY_WARNING_AFTER_SECONDS = 1800.0
_UNSYNCED_NOTICE_SECONDS = 300.0
DISABLE_BACKGROUND_SYNC_ENV = "AGENT_TOOLKIT_DISABLE_BACKGROUND_SYNC"
_SKIPPED = 3
_FETCHED_REF = "refs/agent-toolkit/wi-sync/fetched"


def _files(notes: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    path = sync_record.sync_path(notes)
    return path.with_suffix(".lock"), path.with_suffix(".json")


def read_status(notes: pathlib.Path) -> dict:
    return sync_record.read(notes)


def _syncable(notes: pathlib.Path) -> bool:
    # 決められない時も動かし、ワーカーが理由と戻し方を記録する。 pyfltr: allow-comment(判断の理由)
    return git_sync.sharing(notes) is not None


def run(notes: pathlib.Path, *, retry_transient: bool = False, wait_for_lock: bool = False) -> bool | None:
    if git_sync.sharing(notes) is None:
        return False
    lock, _ = _files(notes)
    lock.parent.mkdir(parents=True, exist_ok=True)
    request = lock.with_suffix(".request")
    while True:
        try:
            held = filelock.FileLock(lock.with_suffix(".worker")).acquire(timeout=-1 if wait_for_lock else 0)
        except filelock.Timeout:
            return None
        with held:
            generation = _generation(request)
            state = _run_worker(notes, filelock.FileLock(lock), retry_transient=retry_transient)
        if _generation(request) == generation:
            break
    return state == "synced"


def _run_worker(notes: pathlib.Path, lock: filelock.BaseFileLock, *, retry_transient: bool) -> str:
    delay = _INITIAL_RETRY_SECONDS
    # 明示の同期が持つ間に始まった要求を捨てない。 pyfltr: allow-comment(判断の理由)
    lock.acquire(timeout=-1)
    try:
        while True:
            state = _synchronize(notes, lock)
            if not retry_transient or state != "retry-pending":
                return state
            _sleep_unlocked(lock, delay)
            delay = min(delay * 2, _MAX_RETRY_SECONDS)
    finally:
        lock.release()


def _sleep_unlocked(lock: filelock.BaseFileLock, seconds: float) -> None:
    """ワーカーの所有は保ち、待つ間の明示の同期を妨げない。 pyfltr: allow-comment(判断の理由)"""
    lock.release()
    time.sleep(seconds)
    lock.acquire(timeout=-1)


def _generation(request: pathlib.Path) -> str | None:
    try:
        return request.read_text(encoding="ascii")
    except FileNotFoundError:
        return None


class _BranchChangedError(Exception):
    pass


class _Transfer:
    """送信中にHEADが進んでも、ロックの中で確定したコミットだけを送る。
    ロックの外で見たHEADは、取り消される着手のコミットを含みうる。 pyfltr: allow-comment(判断の理由)
    """

    def __init__(self, notes: pathlib.Path) -> None:
        self.notes = notes
        self.head = ""
        self.sending = False
        self._known_fetch = sync_record.last_fetch(notes)
        self._target = detached_commit.Upstream("", "", "")
        self._tracked = ""
        self._recorded: tuple[Exception, str] | None = None

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        """放した後に記録すると、間に成功したほかの同期の記録を古い失敗で上書きする。 pyfltr: allow-comment(判断の理由)"""
        with sync.repo_lock(self.notes):
            try:
                yield
            except (OSError, RuntimeError, ActionableError, subprocess.SubprocessError) as error:
                self._recorded = error, sync_record.failed(self.notes, "fetch", error)
                raise

    def begin(self) -> None:
        with self._locked():
            sync.ensure_mutation_allowed(self.notes)
            restore.save_interrupted(self.notes)
            target = git_sync.sharing_target(self.notes)
            if target is None:
                raise RuntimeError("private-notesの送受信先を解決できない")
            self._target = target

    def fetch(self) -> None:
        with sync.repo_lock(self.notes):
            self._known_fetch = sync_record.last_fetch(self.notes)
            self._tracked = git.output(["rev-parse", self._target.tracking], self.notes)
        source = f"+{self._target.ref}:{_FETCHED_REF}"
        git.run_quiet(
            ["fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", self._target.remote, source],
            self.notes,
            forward_error_output=False,
        )

    def integrate(self) -> bool:
        with self._locked():
            sync.ensure_mutation_allowed(self.notes)
            if git_sync.sharing_target(self.notes) != self._target:
                raise _BranchChangedError
            self._record_upstream()
            git_sync.integrate_upstream(self.notes)
            self.head, upstream = git.output(["rev-parse", "HEAD", "@{u}"], self.notes).splitlines()
        self.sending = self.head != upstream
        return self.sending

    def push(self) -> None:
        detached_commit.send(self.notes, self.head, self._target)

    def advanced(self) -> bool:
        self.fetch()
        return not self._contains(self.head, _FETCHED_REF)

    def delivered(self) -> bool:
        return self._contains(_FETCHED_REF, self.head)

    def settled(self) -> bool:
        with sync.repo_lock(self.notes):
            self._record_upstream()
            if self.sending:
                sync_record.sent(self.notes, at_upstream=False)
            return git.output(["rev-parse", "HEAD"], self.notes) == self.head

    def failed(self, error: Exception, *, retrying: bool = False) -> str:
        if self._recorded is not None and self._recorded[0] is error:
            return self._recorded[1]
        if self.sending:
            return sync_record.failed(self.notes, "send", error, retrying=retrying, tip=self.head)
        return sync_record.failed(self.notes, "fetch", error, retrying=retrying, known_fetch=self._known_fetch)

    def _record_upstream(self) -> None:
        # 取得の後にほかの同期が進めた値は、取得した値で巻き戻さない。 pyfltr: allow-comment(判断の理由)
        if git.output(["rev-parse", self._target.tracking], self.notes) == self._tracked:
            git.run_quiet(["update-ref", self._target.tracking, _FETCHED_REF], self.notes, forward_error_output=False)

    def _contains(self, descendant: str, ancestor: str) -> bool:
        with sync.repo_lock(self.notes):
            result = git.run(["merge-base", "--is-ancestor", ancestor, descendant], self.notes, capture_output=True)
        if result.returncode > 1:
            result.check_returncode()
        return result.returncode == 0


def _synchronize(notes: pathlib.Path, lock: filelock.BaseFileLock) -> str:
    for _ in range(3):
        transfer = _Transfer(notes)

        def wait(seconds: float, error: subprocess.CalledProcessError, current: _Transfer = transfer) -> None:
            current.failed(error, retrying=True)
            _sleep_unlocked(lock, seconds)

        try:
            transfer.begin()
            transfer.fetch()
            if transfer.integrate():
                git_sync.push_with_retry(transfer.push, transfer.advanced, transfer.integrate, transfer.delivered, wait=wait)
            if transfer.settled():
                return "synced"
        except _BranchChangedError:
            continue
        except (OSError, RuntimeError, ActionableError, subprocess.SubprocessError) as error:
            return transfer.failed(error)
    return "pending"


def prepare_read(notes: pathlib.Path, *, skip: bool, force: bool) -> None:
    if force and not skip:
        with sync.repo_lock(notes), telling_unsent_after_overlap(notes):
            sync.pull_with_recent_reuse(notes, force_pull=True)
        warn_if_unhealthy(notes)
        return
    shared = False
    with git_sync.continue_undecided():
        shared = git_sync.sharing_target(notes) is not None
    warn_if_unhealthy(notes)
    if not shared:
        return
    _tell_unsynced(notes)
    if skip or not fetch_is_stale(notes):
        return
    try:
        schedule(notes)
    except OSError as error:
        outcome.report_warning(
            f"private-notesの裏の取得を起動できなかった: {error}", next_action="最新の一覧が必要なら --pull を指定する"
        )


@contextlib.contextmanager
def telling_unsent_after_overlap(notes: pathlib.Path) -> Generator[None]:
    overlapped = str(read_status(notes).get("reason")).startswith(git_sync_diagnostics.UNSAVED_CHANGES_REASON)
    yield
    received = "fetch" not in read_status(notes).get("failures", ("fetch",))
    if overlapped and received and (ahead := git_sync.pending_commit_count(notes)):
        outcome.report_warning(
            f"取り込みは完了したが、未送信のコミットが{ahead}件残っている",
            next_action="手元の未コミットの変更もまとめて送るには`atk wi commit`を実行してください。",
        )


def _tell_unsynced(notes: pathlib.Path) -> None:
    fetched = sync.last_pull_time(notes)
    if fetched is not None and 0 <= time.time() - fetched < _UNSYNCED_NOTICE_SECONDS:
        return
    print(
        f"{outcome.INFO_PREFIX}未同期の内容（最終取得: {display_time.format_display_time(fetched)}）。"
        "その後の別の場所での追加と変更を含まない。含めるには--pullを付けて実行し直す",
        file=sys.stderr,
    )


def fetch_is_stale(notes: pathlib.Path) -> bool:
    received = sync.last_pull_time(notes)
    return received is None or not 0 <= time.time() - received < sync.PULL_MIN_INTERVAL_SECONDS


_quiet_checks: dict[pathlib.Path, float] = {}


def schedule_if_stale(notes: pathlib.Path) -> None:
    if os.environ.get(DISABLE_BACKGROUND_SYNC_ENV) == "1":
        return
    key = notes.resolve()
    now = time.monotonic()
    previous = _quiet_checks.get(key)
    if previous is not None and now - previous < sync.PULL_MIN_INTERVAL_SECONDS:
        return
    _quiet_checks[key] = now
    try:
        if fetch_is_stale(notes) and _syncable(notes):
            schedule(notes)
    except OSError:
        return


@contextlib.contextmanager
def exclusive(notes: pathlib.Path, *, timeout: float = 120.0) -> Generator[None]:
    """ワーカーは作業ツリーのロックの外で送信するため、同期で送信する操作がワーカーと重なると、互いの送信が共有先の参照の更
    新で衝突して失敗する。
    ロックの順序はワーカーと同じく、この排他を作業ツリーのロックより先に取る。 pyfltr: allow-comment(判断の理由)
    """
    lock, _ = _files(notes)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(lock, timeout=timeout):
        yield


def _warn_other_copies(notes: pathlib.Path) -> None:
    folder = notes / notes_merge.OTHER_COPIES
    if copies := sorted(path.relative_to(notes).as_posix() for path in folder.rglob("*") if path.is_file()):
        outcome.report_warning(
            f"別の場所での変更と重なったファイルの、使わなかったバージョンが残っている: {'、'.join(copies)}",
            next_action=notes_merge.OTHER_COPIES_ACTION,
        )


def warn_if_unhealthy(notes: pathlib.Path, *, reported: Exception | None = None) -> bool:
    _warn_other_copies(notes)
    status = read_status(notes)
    if status.get("state") not in {"failed", "recovery-required"} or sync_record.already_shown(notes, status.get("reason")):
        return False
    target = git_sync.sharing(notes)
    if target is None or isinstance(target, git_sync.SharingUndecidedError) and sync_record.already_shown(notes, str(target)):
        return False
    timestamp = status.get("at")
    when = display_time.format_display_time(timestamp if isinstance(timestamp, (int, float)) else None)
    problem = "手動回復が必要" if status["state"] == "recovery-required" else "通信または同期に失敗"
    try:
        rebasing = git_sync.is_rebase_in_progress(notes)
    except OSError, subprocess.SubprocessError:
        rebasing = False
    if rebasing:
        if isinstance(reported, git_sync.RebaseInProgressError):
            return True
        next_action = git_sync_diagnostics.rebase_next_action(notes)
    elif str(status.get("reason")).startswith(git_sync_diagnostics.UNSAVED_CHANGES_REASON):
        if isinstance(reported, git_sync.UnsavedChangesError):
            return True
        next_action = status.get("next_action") or git_sync_diagnostics.unsaved_changes_next_action(notes, retry=False)
    elif (found := git_sync.sync_problem(notes)) is not None:
        next_action = found.next_action
    else:
        next_action = f"git -C {notes} statusで原因を確認し、解消後に atk wi pull または atk wi commit を実行してください"
    outcome.report_warning(
        f"以前のprivate-notes同期が未回復（{problem}、{when}）: {status.get('reason') or '原因不明'}",
        next_action=git_sync_diagnostics.after_save(next_action),
    )
    return True


def finish_local_save(notes: pathlib.Path, exit_code: int, *, skip: bool, wait_for_worker: bool = False) -> int:
    warn_if_unhealthy(notes)
    if exit_code:
        return exit_code
    target = git_sync.sharing(notes)
    if target is None:
        return 0
    if isinstance(target, git_sync.SharingUndecidedError):
        git_sync.report_unsent_save(notes)
        return 0
    status = read_status(notes)
    if status.get("state") == "retry-pending":
        last_fetch = sync.last_pull_time(notes)
        if last_fetch is not None and time.time() - last_fetch >= _RETRY_WARNING_AFTER_SECONDS:
            when = display_time.format_display_time(last_fetch)
            print(
                f"警告: private-notesの取得が30分以上成功していない（最終取得: {when}）: "
                f"{status.get('reason') or '通信の一時失敗'}。裏で再試行します。",
                file=sys.stderr,
            )
        else:
            outcome.report_info("private-notesは未送信です。通信が回復したら裏で同期します。")
    if not skip:
        try:
            if wait_for_worker:
                schedule(notes, wait_for_worker=True)
            else:
                schedule(notes)
        except OSError as error:
            outcome.report_warning(
                f"ローカル保存は完了したが、裏の同期を起動できなかった: {error}",
                next_action="atk wi commitで同期する",
            )
            return 0
    return 0


def schedule(notes: pathlib.Path, *, wait_for_worker: bool = False) -> None:
    if os.environ.get(DISABLE_BACKGROUND_SYNC_ENV) == "1" or not _syncable(notes):
        return
    lock, _ = _files(notes)
    lock.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(lock.with_suffix(".request"), uuid.uuid4().hex)
    if not wait_for_worker and _worker_running(lock):
        return
    worker = _start_worker(notes, *(["--once"] if wait_for_worker else []))
    if wait_for_worker:
        worker.wait()
        if read_status(notes).get("state") == "retry-pending":
            schedule(notes)
    else:
        threading.Thread(target=worker.wait, daemon=True).start()


def _worker_running(lock: pathlib.Path) -> bool:
    try:
        with filelock.FileLock(lock.with_suffix(".worker"), timeout=0):
            return False
    except filelock.Timeout:
        return True


def _start_worker(notes: pathlib.Path, *options: str) -> subprocess.Popen[bytes]:
    root = pathlib.Path(__file__).resolve().parents[3]
    worker, _ = start_detached_process(
        module_launch.command(root, "agent_toolkit._atk.wi.background_sync", str(notes.resolve()), *options),
        windows=os.name == "nt",
    )
    return worker


def follow_upstream(notes: pathlib.Path, stop: threading.Event, *, archive: bool = False) -> bool | None:
    if stop.is_set() or os.environ.get(DISABLE_BACKGROUND_SYNC_ENV) == "1":
        return None
    target = git_sync.sharing(notes)
    if target is None:
        return False
    lock, _ = _files(notes)
    lock.parent.mkdir(parents=True, exist_ok=True)
    if _worker_running(lock):
        return None
    before = sync_record.read(notes)
    try:
        with process_tree.cancel_scope(stop):
            changed = (
                archive
                or isinstance(target, git_sync.SharingUndecidedError)
                or git_sync.is_rebase_in_progress(notes)
                or _differs_from_remote(notes, target)
            )
    except process_tree.ProcessCancelled:
        return None
    if not changed:
        with contextlib.suppress(filelock.Timeout), filelock.FileLock(lock, timeout=0):
            sync_record.fetched(notes, unless_changed_from=before)
        return False
    worker = _start_worker(notes, "--periodic", *(["--archive"] if archive else []))
    while worker.poll() is None:
        if stop.wait(0.2):
            return None
    if worker.returncode == _SKIPPED or worker.returncode < 0:
        return None
    result = read_status(notes)
    if worker.returncode or result.get("state") in sync_record.UNRESOLVED:
        raise ValueError(result.get("reason") or "private-notesの同期を完了できない")
    return True


def _differs_from_remote(notes: pathlib.Path, target: detached_commit.Upstream) -> bool:
    listed = git.run(
        ["ls-remote", "--exit-code", "--refs", "--", target.remote, target.ref],
        notes,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    return {listed[0]} != set(git.output(["rev-parse", "HEAD", target.tracking], notes).splitlines())


def _main(arguments: list[str]) -> int:
    notes, options = pathlib.Path(arguments[0]), arguments[1:]
    once = "--once" in options
    with git_sync.LOCK_OPERATION.set("background-sync"):
        synced = run(notes, retry_transient=not once and "--periodic" not in options, wait_for_lock=once)
        if synced is None:
            return _SKIPPED
        if synced and "--archive" in options:
            from agent_toolkit._atk.wi import archive_writer  # noqa: PLC0415  # pylint: disable=import-outside-toplevel,cyclic-import

            archive_writer.run_recorded(notes)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
