"""ローカル保存を妨げずにprivate-notesの送受信を行う。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Generator

import filelock

from agent_toolkit._atk import config_shared_merge, detached_commit, git_sync, git_sync_diagnostics, outcome
from agent_toolkit._atk.wi import restore, sync
from agent_toolkit._common import display_time, inherited_venv, network_failures, process_tree, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
from agent_toolkit._common.windows_job import start_detached_process
from agent_toolkit._git import command as git

_INITIAL_RETRY_SECONDS = 5.0
_MAX_RETRY_SECONDS = 300.0
_RETRY_WARNING_AFTER_SECONDS = 1800.0
DISABLE_BACKGROUND_SYNC_ENV = "AGENT_TOOLKIT_DISABLE_BACKGROUND_SYNC"
_SKIPPED = 3
"""ほかのworkerが動いていて、同期を始めなかった時の終了コード。  pyfltr: allow-comment"""
_FETCHED_REF = "refs/agent-toolkit/wi-sync/fetched"


def _files(notes: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    key = hashlib.sha256(os.fsencode(notes.resolve())).hexdigest()
    root = state_paths.state_dir() / "wi-sync"
    return root / f"{key}.lock", root / f"{key}.json"


def read_status(notes: pathlib.Path) -> dict:
    _, path = _files(notes)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _report(path: pathlib.Path, state: str, *, last_fetch: float | None, reason: str | None = None) -> None:
    atomic_write(path, json.dumps({"state": state, "at": time.time(), "last_fetch": last_fetch, "reason": reason}))


def _syncable(notes: pathlib.Path) -> bool:
    # rebase中はHEADがbranchから離れ、送受信先を解決できない。  # pyfltr: allow-comment
    return sync.has_remote(notes) or git_sync.is_rebase_in_progress(notes)


def run(notes: pathlib.Path, *, retry_transient: bool = False, wait_for_lock: bool = False) -> bool | None:
    if not _syncable(notes):
        return False
    lock, path = _files(notes)
    path.parent.mkdir(parents=True, exist_ok=True)
    request = lock.with_suffix(".request")
    while True:
        try:
            with filelock.FileLock(lock.with_suffix(".worker"), timeout=-1 if wait_for_lock else 0):
                generation = _generation(request)
                _run_worker(notes, filelock.FileLock(lock), path, retry_transient=retry_transient)
        except filelock.Timeout:
            return None
        if _generation(request) == generation:
            break
    return read_status(notes).get("state") == "synced"


def _run_worker(notes: pathlib.Path, lock: filelock.BaseFileLock, path: pathlib.Path, *, retry_transient: bool) -> None:
    """同期する。通信の一時失敗は、`retry_transient`のときだけ回復するまで間隔を広げて繰り返す。  pyfltr: allow-comment"""
    delay = _INITIAL_RETRY_SECONDS
    # 明示の同期が持つ間に始まった要求を捨てない。  # pyfltr: allow-comment
    lock.acquire(timeout=-1)
    try:
        while True:
            _synchronize(notes, path, lock)
            if not retry_transient or read_status(notes).get("state") != "retry-pending":
                return
            _sleep_unlocked(lock, delay)
            delay = min(delay * 2, _MAX_RETRY_SECONDS)
    finally:
        lock.release()


def _sleep_unlocked(lock: filelock.BaseFileLock, seconds: float) -> None:
    """workerの所有は保ち、待つ間の明示の同期を妨げない。  pyfltr: allow-comment"""
    lock.release()
    time.sleep(seconds)
    lock.acquire(timeout=-1)


def _error_text(error: subprocess.CalledProcessError) -> str:
    raw = error.stderr
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw or ""


def _failure_reason(error: subprocess.CalledProcessError) -> str:
    return diagnostic_excerpt(_error_text(error) or str(error), tail_chars=650, collapse_whitespace=True).strip()


def _record_git_failure(status: pathlib.Path, error: subprocess.CalledProcessError, last_fetch: float | None) -> None:
    temporary = network_failures.is_transient_process_failure(error.returncode, _error_text(error))
    _report(status, "retry-pending" if temporary else "failed", last_fetch=last_fetch, reason=_failure_reason(error))


def _generation(request: pathlib.Path) -> str | None:
    try:
        return request.read_text(encoding="ascii")
    except FileNotFoundError:
        return None


class _BranchChangedError(Exception):
    pass


class _Transfer:
    """作業ツリーのロックの外で送受信し、ロックの中で取り込む。  pyfltr: allow-comment

    送信中にHEADが進んでも、ロックの中で確定したcommitだけを送る。
    ロックの外で見たHEADは、取り消される着手のcommitを含みうる。
    """

    def __init__(self, notes: pathlib.Path, last_fetch: float | None) -> None:
        self.notes = notes
        self.last_fetch = last_fetch
        self.head = ""
        with sync.repo_lock(notes):
            sync.ensure_mutation_allowed(notes)
            restore.save_interrupted(notes)
            self._target = detached_commit.upstream(notes)
        self._tracked = ""

    def fetch(self) -> None:
        with sync.repo_lock(self.notes):
            self._tracked = git.output(["rev-parse", self._target.tracking], self.notes)
        source = f"+{self._target.ref}:{_FETCHED_REF}"
        git.run_quiet(
            ["fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", self._target.remote, source],
            self.notes,
            forward_error_output=False,
        )

    def integrate(self) -> bool:
        """取得した上流を取り込み、送るcommitを確定する。送るものがあるかを返す。  pyfltr: allow-comment"""
        with sync.repo_lock(self.notes):
            sync.ensure_mutation_allowed(self.notes)
            if detached_commit.upstream(self.notes) != self._target:
                raise _BranchChangedError
            self._record_upstream()
            git_sync.integrate_upstream(self.notes, redundant_divergence=sync.redundant_terminal_divergence)
            self.last_fetch = time.time()
            self.head, upstream = git.output(["rev-parse", "HEAD", "@{u}"], self.notes).splitlines()
        return self.head != upstream

    def push(self) -> None:
        detached_commit.send(self.notes, self.head, self._target)

    def advanced(self) -> bool:
        self.fetch()
        return not self._contains(self.head, _FETCHED_REF)

    def delivered(self) -> bool:
        return self._contains(_FETCHED_REF, self.head)

    def settled(self) -> bool:
        """送信の間に、手元の履歴が進んでいないかを返す。  pyfltr: allow-comment"""
        with sync.repo_lock(self.notes):
            self._record_upstream()
            return git.output(["rev-parse", "HEAD"], self.notes) == self.head

    def _record_upstream(self) -> None:
        # 取得の後にほかの同期が進めた値は、取得した値で巻き戻さない。  # pyfltr: allow-comment
        if git.output(["rev-parse", self._target.tracking], self.notes) == self._tracked:
            git.run_quiet(["update-ref", self._target.tracking, _FETCHED_REF], self.notes, forward_error_output=False)

    def _contains(self, descendant: str, ancestor: str) -> bool:
        with sync.repo_lock(self.notes):
            result = git.run(["merge-base", "--is-ancestor", ancestor, descendant], self.notes, capture_output=True)
        if result.returncode > 1:
            result.check_returncode()
        return result.returncode == 0


def _synchronize(notes: pathlib.Path, status: pathlib.Path, lock: filelock.BaseFileLock) -> None:
    """取り込みと送信を行い、結果を記録する。同期の間に進んだ更新も、上限まで続けて送る。  pyfltr: allow-comment"""
    last_fetch = read_status(notes).get("last_fetch")
    try:
        for _ in range(3):
            transfer = _Transfer(notes, last_fetch)

            def wait(seconds: float, error: subprocess.CalledProcessError, current: _Transfer = transfer) -> None:
                _report(status, "retry-pending", last_fetch=current.last_fetch, reason=_failure_reason(error))
                _sleep_unlocked(lock, seconds)

            try:
                transfer.fetch()
                if transfer.integrate():
                    git_sync.push_with_retry(
                        transfer.push, transfer.advanced, transfer.integrate, transfer.delivered, wait=wait
                    )
                settled = transfer.settled()
            except _BranchChangedError:
                continue
            finally:
                last_fetch = transfer.last_fetch
            if settled:
                _report(status, "synced", last_fetch=last_fetch)
                return
        _report(status, "pending", last_fetch=last_fetch)
    except git_sync.RebaseInProgressError as error:
        _report(status, "recovery-required", last_fetch=last_fetch, reason=str(error))
    except git_sync.DivergenceError as error:
        _report(status, "recovery-required", last_fetch=last_fetch, reason=_divergence_reason(notes, error))
    except subprocess.CalledProcessError as error:
        _record_git_failure(status, error, last_fetch)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        _report(status, "failed", last_fetch=last_fetch, reason=str(error))


def _divergence_reason(notes: pathlib.Path, error: git_sync.DivergenceError) -> str:
    if error.dirty:
        return "未保存の変更があるため履歴の分岐を解消できない"
    names = "、".join(config_shared_merge.conflicts(notes) or ())
    return "private-notesのrebaseを完了できない" + (f"（競合: {names}）" if names else "")


def prepare_read(notes: pathlib.Path, *, skip: bool, force: bool) -> None:
    if force and not skip:
        with sync.repo_lock(notes):
            sync.pull_with_recent_reuse(notes, force_pull=True)
            explicit_sync_finished(notes)
        warn_if_unhealthy(notes)
        return
    warn_if_unhealthy(notes)
    if skip:
        return
    if not sync.has_remote(notes):
        return
    if not fetch_is_stale(notes):
        return
    try:
        schedule(notes)
    except OSError as error:
        outcome.report_warning(
            f"private-notesの裏の取得を起動できなかった: {error}", next_action="最新の一覧が必要なら --pull を指定する"
        )


def fetch_is_stale(notes: pathlib.Path) -> bool:
    last_fetch = read_status(notes).get("last_fetch")
    if isinstance(last_fetch, (int, float)) and time.time() - last_fetch < sync.PULL_MIN_INTERVAL_SECONDS:
        return False
    return not (last_fetch is None and sync.pulled_recently(notes))


_quiet_checks: dict[pathlib.Path, float] = {}


def schedule_if_stale(notes: pathlib.Path) -> None:
    """WIを操作しない入口（共有設定の読込など）から、最終取得が古ければ裏の取得を予約する。  pyfltr: allow-comment

    警告を出さず読込も待たせないため、取得結果は次の読込から反映される。
    hookと委譲先の起動のたびに通るので、同じプロセスでは間隔内の再判定を省き、
    upstreamの判定（gitの起動）を重ねない。
    """
    if os.environ.get(DISABLE_BACKGROUND_SYNC_ENV) == "1":
        return
    key = notes.resolve()
    now = time.monotonic()
    previous = _quiet_checks.get(key)
    if previous is not None and now - previous < sync.PULL_MIN_INTERVAL_SECONDS:
        return
    _quiet_checks[key] = now
    try:
        if fetch_is_stale(notes) and sync.has_remote(notes):
            schedule(notes)
    except OSError:
        # 予約の失敗で設定の読込を止めない。  # pyfltr: allow-comment
        # 失敗が続く場合は、次の`atk wi`の操作と`atk config list`の最終取得の表示で気付ける。  # pyfltr: allow-comment
        return


def last_fetch_time(notes: pathlib.Path) -> float | None:
    last_fetch = read_status(notes).get("last_fetch")
    candidates = [last_fetch] if isinstance(last_fetch, (int, float)) else []
    with contextlib.suppress(OSError):
        candidates.append((notes / ".git" / "FETCH_HEAD").stat().st_mtime)
    return max(candidates, default=None)


@contextlib.contextmanager
def exclusive(notes: pathlib.Path, *, timeout: float = 120.0) -> Generator[None]:
    """workerの実行と排他する。  pyfltr: allow-comment

    workerは作業ツリーのロックの外で送信するため、同期で送信する操作がworkerと重なると、
    互いの送信が共有先の参照の更新で衝突して失敗する。ロックの順序はworkerと同じく、この排他を作業ツリーのロックより先に取る。
    待機の上限を超えると`filelock.Timeout`を送出する。
    """
    lock, _ = _files(notes)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(lock, timeout=timeout):
        yield


def warn_if_unhealthy(notes: pathlib.Path) -> bool:
    status = read_status(notes)
    if status.get("state") not in {"failed", "recovery-required"}:
        return False
    timestamp = status.get("at")
    when = display_time.format_display_time(timestamp if isinstance(timestamp, (int, float)) else None)
    problem = "手動回復が必要" if status["state"] == "recovery-required" else "通信または同期に失敗"
    outcome.report_warning(
        f"以前のprivate-notes同期が未回復（{problem}、{when}）: {status.get('reason') or '原因不明'}",
        next_action=git_sync_diagnostics.rebase_next_action(notes)
        if git_sync.is_rebase_in_progress(notes)
        else f"git -C {notes} statusで原因を確認し、解消後に atk wi pull または atk wi commit を実行してください",
    )
    return True


def finish_local_save(notes: pathlib.Path, exit_code: int, *, skip: bool, wait_for_worker: bool = False) -> int:
    warn_if_unhealthy(notes)
    if exit_code:
        return exit_code
    status = read_status(notes)
    if status.get("state") == "retry-pending":
        last_fetch = status.get("last_fetch")
        if isinstance(last_fetch, (int, float)) and time.time() - last_fetch >= _RETRY_WARNING_AFTER_SECONDS:
            when = display_time.format_display_time(last_fetch)
            print(
                f"警告: private-notesの取得が30分以上成功していない（最終取得: {when}）: "
                f"{status.get('reason') or '通信の一時失敗'}。裏で再試行します。",
                file=sys.stderr,
            )
        else:
            outcome.report_info("private-notesは未送信です。通信が回復したら裏で同期します。")
    if not skip and sync.has_remote(notes):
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


def explicit_sync_finished(notes: pathlib.Path) -> None:
    if not sync.has_remote(notes):
        return
    _, status = _files(notes)
    status.parent.mkdir(parents=True, exist_ok=True)
    ahead = git_sync.pending_commit_count(notes)
    if ahead == 0:
        _report(status, "synced", last_fetch=time.time())
    elif isinstance(ahead, int):
        previous = read_status(notes)
        _report(status, previous.get("state") or "pending", last_fetch=time.time(), reason=previous.get("reason"))


def schedule(notes: pathlib.Path, *, wait_for_worker: bool = False) -> None:
    """裏の同期workerを起動する。

    `wait_for_worker`では稼働中のworkerがあっても戻らず、その終了を待ってから今回の要求を同期するworkerの終了まで待つ。
    稼働中のworkerだけに任せると、呼出元が同期の完了前に終わる。
    pyfltr: allow-comment
    """
    if os.environ.get(DISABLE_BACKGROUND_SYNC_ENV) == "1" or not _syncable(notes):
        return
    lock, _ = _files(notes)
    lock.parent.mkdir(parents=True, exist_ok=True)
    # 稼働中のworkerに追送を伝え、最後の送信と親の新しいcommitが交差しても次の取得を行う。  # pyfltr: allow-comment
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
    environment = os.environ.copy()
    root = str(pathlib.Path(__file__).resolve().parents[3])
    previous = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = root + (os.pathsep + previous if previous else "")
    inherited_venv.record_launch_value(environment, "PYTHONPATH", previous)
    worker, _ = start_detached_process(
        [sys.executable, "-P", "-m", __name__, str(notes.resolve()), *options], windows=os.name == "nt", env=environment
    )
    return worker


def follow_upstream(notes: pathlib.Path, stop: threading.Event, *, archive: bool = False) -> bool | None:
    """上流の先端だけを照会し、送受信するものがある時だけworkerを始めて終わりを待つ。

    同期した時は真、送受信するものがなかった時は偽、`stop`かほかのworkerの稼働で見送った時は`None`を返す。
    失敗は`ValueError`か照会の例外で返す。`stop`の後もworkerは残り、途中で止められても次の同期が続きから行う。
    `archive`では、送受信するものがなくても、workerが同期の後に完了WIを退避する。  pyfltr: allow-comment
    """
    if stop.is_set() or os.environ.get(DISABLE_BACKGROUND_SYNC_ENV) == "1":
        return None
    if not _syncable(notes):
        return False
    lock, status = _files(notes)
    lock.parent.mkdir(parents=True, exist_ok=True)
    if _worker_running(lock):
        return None
    try:
        with process_tree.cancel_scope(stop):
            changed = archive or git_sync.is_rebase_in_progress(notes) or _differs_from_remote(notes)
    except process_tree.ProcessCancelled:
        return None
    if not changed:
        with contextlib.suppress(filelock.Timeout), filelock.FileLock(lock, timeout=0):
            _report(status, "synced", last_fetch=time.time())
        return False
    worker = _start_worker(notes, "--periodic", *(["--archive"] if archive else []))
    while worker.poll() is None:
        if stop.wait(0.2):
            return None
    if worker.returncode == _SKIPPED or worker.returncode < 0:
        # 先に始まったworkerに任せたか、サービスの停止の合図が先に届いた。  # pyfltr: allow-comment
        return None
    result = read_status(notes)
    if worker.returncode or result.get("state") in {"failed", "recovery-required", "retry-pending"}:
        raise ValueError(result.get("reason") or "private-notesの同期を完了できない")
    return True


def _differs_from_remote(notes: pathlib.Path) -> bool:
    target = detached_commit.upstream(notes)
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
