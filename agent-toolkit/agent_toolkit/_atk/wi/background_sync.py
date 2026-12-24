"""ローカル保存を妨げずにprivate-notesの送受信を行う。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Generator

import filelock

from agent_toolkit._atk import config_shared_merge, git_sync, git_sync_diagnostics, outcome
from agent_toolkit._atk.config_settings import SHARED_SETTINGS_FILENAME, SHARED_SETTINGS_MIGRATION_MESSAGE
from agent_toolkit._atk.wi import restore, sync
from agent_toolkit._common import display_time, inherited_venv, network_failures, process_tree, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
from agent_toolkit._common.windows_job import start_detached_process
from agent_toolkit._git import command as git

PERIODIC_STOP: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar("periodic_stop", default=None)
REF_STOP: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar("ref_stop", default=None)
_INITIAL_RETRY_SECONDS = 5.0
_MAX_RETRY_SECONDS = 300.0
_RETRY_WARNING_AFTER_SECONDS = 1800.0
DISABLE_BACKGROUND_SYNC_ENV = "AGENT_TOOLKIT_DISABLE_BACKGROUND_SYNC"


class _PushRefused(Exception):
    """remoteが参照の更新を拒否し、送ったcommitを受け取っていない。  pyfltr: allow-comment"""

    def __init__(self, error: subprocess.CalledProcessError, last_fetch: float | None) -> None:
        super().__init__(str(error))
        self.error = error
        self.last_fetch = last_fetch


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


def run(notes: pathlib.Path, *, retry_transient: bool = False, wait_for_lock: bool = False) -> bool | None:
    if not sync.has_remote(notes):
        return False
    lock, path = _files(notes)
    path.parent.mkdir(parents=True, exist_ok=True)
    request = lock.with_suffix(".request")
    while True:
        try:
            with filelock.FileLock(lock.with_suffix(".worker"), timeout=-1 if wait_for_lock else 0):
                generation = _generation(request)
                _run_worker(notes, lock, path, retry_transient=retry_transient)
        except filelock.Timeout, process_tree.ProcessCancelled:
            return None
        if _generation(request) == generation:
            break
    return read_status(notes).get("state") == "synced"


def _run_worker(notes: pathlib.Path, lock: pathlib.Path, path: pathlib.Path, *, retry_transient: bool) -> None:
    """同期を終えるまで繰り返す。  pyfltr: allow-comment

    pushをremoteが拒否したら、理由の文言によらず、上限まで間隔を空けて取り直しから送り直す。
    同時のpushとの競合と恒久的な拒否は、Gitの版とホスティングで文言が違い区別できないので、上限で失敗として残す。
    通信の一時失敗（remoteの中の通信の失敗を理由にした拒否を含む）は、`retry_transient`のときだけ回復するまで繰り返す。
    """
    delay = _INITIAL_RETRY_SECONDS
    refusal_delays = iter(git_sync._REMOTE_PUSH_RETRY_DELAYS)
    recovering = False
    while True:
        refusal_delay = None
        # workerの所有は保つが、復旧と送り直しを待つ間は明示同期を妨げない。  # pyfltr: allow-comment
        try:
            with filelock.FileLock(lock, timeout=delay if recovering else 0):
                refused = _synchronize_until_settled(notes, path)
                if refused is not None:
                    refusal_delay = next(refusal_delays, None)
                    if refusal_delay is None:
                        _record_git_failure(path, refused.error, refused.last_fetch)
                    else:
                        _report(path, "retry-pending", last_fetch=refused.last_fetch, reason=_failure_reason(refused.error))
        except filelock.Timeout:
            if not recovering:
                raise
        if refusal_delay is not None:
            recovering = True
            _wait_before_resend(refusal_delay)
            continue
        if not retry_transient or read_status(notes).get("state") != "retry-pending":
            return
        recovering = True
        time.sleep(delay)
        delay = min(delay * 2, _MAX_RETRY_SECONDS)


def _synchronize_until_settled(notes: pathlib.Path, path: pathlib.Path) -> _PushRefused | None:
    """同期の間に進んだ更新を続けて取り込む。最後のpushをremoteが拒否したままなら、その拒否を返す。  pyfltr: allow-comment"""
    refused = None
    for _ in range(3):
        refused = None
        try:
            if not _synchronize(notes, path):
                break
        except _PushRefused as error:
            refused = error
            # `! [rejected]`は上流が進んだ印なので待たずに取り込み、他は相手の処理の終わりを待つ。  # pyfltr: allow-comment
            if "[remote rejected]" in _error_text(error.error):
                break
    return refused


def _wait_before_resend(seconds: float) -> None:
    stop = PERIODIC_STOP.get()
    if stop is None:
        time.sleep(seconds)
    elif stop.wait(seconds):
        raise process_tree.ProcessCancelled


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


@contextlib.contextmanager
def _worker_lock(notes: pathlib.Path, stop: threading.Event | None) -> Generator[None]:
    try:
        acquired = sync.repo_lock(notes).acquire(cancel_check=stop.is_set if stop is not None else None)
    except filelock.Timeout:
        if stop is not None and stop.is_set():
            raise process_tree.ProcessCancelled from None
        raise
    with acquired:
        if stop is not None and stop.is_set():
            raise process_tree.ProcessCancelled
        yield


def _ordinary_objects(notes: pathlib.Path) -> pathlib.Path | None:
    shallow, objects = git.output(
        ["rev-parse", "--is-shallow-repository", "--path-format=absolute", "--git-path", "objects"], notes
    ).splitlines()
    if shallow != "false":
        return None
    partial = git.run(
        ["config", "--get-regexp", r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$"],
        notes,
        capture_output=True,
        text=True,
    )
    if partial.returncode != 1:
        partial.check_returncode()
        if any(
            not line.lower().endswith((".promisor false", ".promisor no", ".promisor 0", ".promisor off"))
            for line in partial.stdout.splitlines()
        ):
            return None
    return pathlib.Path(objects)


def _receive_environment(objects: pathlib.Path, quarantine: pathlib.Path) -> dict[str, str]:
    # 元のGitディレクトリとHEADで条件付きincludeを解決し、受信物だけを分離する。  # pyfltr: allow-comment
    (quarantine / "info").mkdir()
    (quarantine / "info" / "alternates").write_bytes(os.fsencode(objects.as_posix()) + b"\n")
    return git.repository_environment(GIT_OBJECT_DIRECTORY=str(quarantine))


def _quote_alternate_directory(path: pathlib.Path) -> str:
    escaped = (
        path.as_posix().replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _pack_environment(objects: pathlib.Path, quarantine: pathlib.Path) -> dict[str, str]:
    """一時packを移し先のobjects配下で作らせ、別ファイルシステムの一時領域からの改名を防ぐ。  pyfltr: allow-comment"""
    return git.repository_environment(
        GIT_OBJECT_DIRECTORY=str(objects), GIT_ALTERNATE_OBJECT_DIRECTORIES=_quote_alternate_directory(quarantine)
    )


def _receive(notes: pathlib.Path, remote: str, ref: str, before: str, env: dict[str, str]) -> str:
    def tip() -> str:
        output = git.output(["ls-remote", "--exit-code", "--refs", "--", remote, ref], notes)
        for line in output.splitlines():
            oid, _, name = line.partition("\t")
            if name == ref:
                return oid
        raise RuntimeError("private-notesの上流ブランチを確認できない")

    if tip() == before:
        return before
    git.run(
        [
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--refmap=",
            "--no-auto-maintenance",
            "--no-write-commit-graph",
            "--no-prune",
            "--no-recurse-submodules",
            "--",
            remote,
            ref,
        ],
        cwd=notes,
        env=env,
        check=True,
        capture_output=True,
        recover_stale_lock=False,
    )
    return tip()


@contextlib.contextmanager
def _periodic_transfer(stop: threading.Event | None) -> Generator[None]:
    # GitがSIGTERMでロックを解放できる環境だけで通信を取り消す。  # pyfltr: allow-comment
    if stop is None or os.name != "posix":
        yield
    else:
        with process_tree.cancel_scope(stop):
            yield


def _synchronize(notes: pathlib.Path, status: pathlib.Path) -> bool:
    if not sync.has_remote(notes):
        return False
    last_fetch = read_status(notes).get("last_fetch")
    try:
        stop = PERIODIC_STOP.get()
        with _worker_lock(notes, stop):
            sync.ensure_mutation_allowed(notes)
            restore.save_interrupted(notes)
            remote, ref, tracking = _upstream_refs(notes)
            before = git.output(["rev-parse", tracking], notes)
            objects = _ordinary_objects(notes) if stop is not None else None
        fetched_ref = "refs/agent-toolkit/wi-sync/fetched"
        with contextlib.ExitStack() as stack:
            if stop is not None and objects is not None:
                quarantine = pathlib.Path(stack.enter_context(tempfile.TemporaryDirectory()))
                receive_env = _receive_environment(objects, quarantine)
                pack_env = _pack_environment(objects, quarantine)
                with process_tree.cancel_scope(stop):
                    received = _receive(notes, remote, ref, before, receive_env), pack_env, objects
            else:
                received = None
                with _periodic_transfer(stop):
                    git.run(
                        ["fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", remote, f"+{ref}:{fetched_ref}"],
                        cwd=notes,
                        check=True,
                        capture_output=True,
                    )
            stack.enter_context(_worker_lock(notes, stop))
            sync.ensure_mutation_allowed(notes)
            if _upstream_refs(notes) != (remote, ref, tracking) or git.output(["rev-parse", tracking], notes) != before:
                _report(status, "pending", last_fetch=last_fetch)
                return True
            if received is None:
                upstream = git.output(["rev-parse", fetched_ref], notes)
            else:
                upstream, pack_env, objects = received
                if upstream != before:
                    # 受信中に先端が進み、再照会したcommitが手元になければ再取得する。  # pyfltr: allow-comment
                    if git.run(
                        ["cat-file", "-e", f"{upstream}^{{commit}}"], notes, env=pack_env, capture_output=True
                    ).returncode:
                        _report(status, "pending", last_fetch=last_fetch)
                        return True
                    (objects / "pack").mkdir(exist_ok=True)
                    git.run(
                        ["pack-objects", "--revs", "--non-empty", "--quiet", str(objects / "pack" / "pack")],
                        notes,
                        input=f"{upstream}\n^{before}\n",
                        text=True,
                        env=pack_env,
                        capture_output=True,
                        check=True,
                    )
            if stop is not None and stop.is_set():
                raise process_tree.ProcessCancelled
            # 単一refの更新だけに猶予後の合図を渡す。作業ツリーを変えるmergeやrebaseは途中で止めない。  # pyfltr: allow-comment
            with _periodic_transfer(REF_STOP.get()):
                git.run(["update-ref", tracking, upstream, before], cwd=notes, check=True, capture_output=True)
            with _periodic_transfer(stop):
                ahead = git.run(["merge-base", "--is-ancestor", upstream, "HEAD"], cwd=notes, check=False)
            if ahead.returncode == 1:
                with _periodic_transfer(stop):
                    behind = git.run(["merge-base", "--is-ancestor", "HEAD", upstream], cwd=notes, check=False)
                if stop is not None and stop.is_set():
                    raise process_tree.ProcessCancelled
                if behind.returncode == 0:
                    git.run(["merge", "--ff-only", upstream], cwd=notes, check=True, capture_output=True)
                elif behind.returncode == 1:
                    if not _rebase(notes, status, upstream, last_fetch):
                        return False
                else:
                    raise RuntimeError("private-notesの先行commitを判定できない")
            elif ahead.returncode != 0:
                raise RuntimeError("private-notesのupstreamを解決できない")
            if stop is not None and stop.is_set():
                raise process_tree.ProcessCancelled
            last_fetch = time.time()
            head = git.output(["rev-parse", "HEAD"], notes)
        if head != upstream:
            # 送信中にHEADが進んでも、排他区間で取得したcommitだけを送る。  # pyfltr: allow-comment
            try:
                with _periodic_transfer(stop):
                    git.run(["push", "--", remote, f"{head}:{ref}"], cwd=notes, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as error:
                if git_sync.push_refused(error):
                    raise _PushRefused(error, last_fetch) from error
                raise
        with _worker_lock(notes, stop):
            current = git.output(["rev-parse", "HEAD"], notes)
        pending = current != head
        _report(status, "pending" if pending else "synced", last_fetch=last_fetch)
        return pending
    except git_sync.RebaseInProgressError as error:
        _report(status, "recovery-required", last_fetch=last_fetch, reason=str(error))
    except subprocess.CalledProcessError as error:
        _record_git_failure(status, error, last_fetch)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        _report(status, "failed", last_fetch=last_fetch, reason=str(error))
    return False


def _rebase(notes: pathlib.Path, status: pathlib.Path, upstream: str, last_fetch: float | None) -> bool:
    if git_sync.is_worktree_dirty(notes):
        _report(status, "recovery-required", last_fetch=last_fetch, reason="未保存の変更があるため履歴の分岐を解消できない")
        return False
    try:
        if not git_sync.keep_remote_initial_file(notes, SHARED_SETTINGS_FILENAME, SHARED_SETTINGS_MIGRATION_MESSAGE):
            git.run([*git_sync.REBASE, upstream], cwd=notes, check=True, capture_output=True)
    except subprocess.CalledProcessError:
        if not git_sync.is_rebase_in_progress(notes):
            raise
        if git_sync.continue_mergeable_rebase(notes):
            return True
        names = "、".join(config_shared_merge.conflicts(notes) or ())
        reason = "private-notesのrebaseを完了できない" + (f"（競合: {names}）" if names else "")
        _report(status, "recovery-required", last_fetch=last_fetch, reason=reason)
        return False
    return True


def _upstream_refs(notes: pathlib.Path) -> tuple[str, str, str]:
    refspec = git.output(
        [
            "for-each-ref",
            "--format=%(upstream:remotename)%09%(upstream:remoteref)%09%(upstream)",
            git.output(["symbolic-ref", "HEAD"], notes),
        ],
        notes,
    ).split("\t")
    if (
        len(refspec) != 3
        or not refspec[0]
        or not refspec[1].startswith("refs/heads/")
        or not refspec[2].startswith("refs/remotes/")
    ):
        raise RuntimeError("private-notesの送受信先を解決できない")
    return refspec[0], refspec[1], refspec[2]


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
    if os.environ.get(DISABLE_BACKGROUND_SYNC_ENV) == "1" or not sync.has_remote(notes):
        return
    lock, _ = _files(notes)
    lock.parent.mkdir(parents=True, exist_ok=True)
    # 稼働中のworkerに追送を伝え、最後の送信と親の新しいcommitが交差しても次の取得を行う。  # pyfltr: allow-comment
    atomic_write(lock.with_suffix(".request"), uuid.uuid4().hex)
    if not wait_for_worker:
        try:
            with filelock.FileLock(lock.with_suffix(".worker"), timeout=0):
                pass
        except filelock.Timeout:
            return
    environment = os.environ.copy()
    root = str(pathlib.Path(__file__).resolve().parents[3])
    previous = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = root + (os.pathsep + previous if previous else "")
    inherited_venv.record_launch_value(environment, "PYTHONPATH", previous)
    worker, _ = start_detached_process(
        [sys.executable, "-P", "-m", __name__, str(notes.resolve()), *(["--once"] if wait_for_worker else [])],
        windows=os.name == "nt",
        env=environment,
    )
    if wait_for_worker:
        worker.wait()
        if read_status(notes).get("state") == "retry-pending":
            schedule(notes)
    else:
        threading.Thread(target=worker.wait, daemon=True).start()


if __name__ == "__main__":
    once = "--once" in sys.argv[2:]
    with git_sync.LOCK_OPERATION.set("background-sync"):
        run(pathlib.Path(sys.argv[1]), retry_transient=not once, wait_for_lock=once)
