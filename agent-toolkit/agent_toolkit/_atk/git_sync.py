"""pullとpushの失敗も呼び出し元の実行主体が次の操作を決められる必要があるため、失敗理由を示すgitの出力に続けて、本モジュ
ールが確認コマンドと再実行の手順を出力する。
前提条件の確認と失敗時の復元は、その操作が書き込む対象パスへ限定する。
共有Git作業コピーへ複数の実行主体が並行して書き込むため、repo全体を対象とする前提と復元は他の主体の成果を壊すか、その
操作を恒常的に成立させなくする。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterable
from typing import Protocol

from agent_toolkit._atk import config_shared_merge as _shared_merge
from agent_toolkit._atk import git_sync_diagnostics as _diagnostics
from agent_toolkit._atk import git_sync_lock as _lock
from agent_toolkit._atk import interrupted_save as _interrupted_save
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._git import command as _git_command
lazy from agent_toolkit._atk import config_settings as _config_settings

GIT_TIMEOUT_NEXT_ACTION = _diagnostics.GIT_TIMEOUT_NEXT_ACTION
GitSyncError = _diagnostics.GitSyncError
REBASE = _shared_merge.REBASE
RebaseInProgressError = _diagnostics.RebaseInProgressError
git_timeout_reason = _diagnostics.git_timeout_reason
is_reported = _diagnostics.is_reported
mark_reported = _diagnostics.mark_reported
LOCK_HOLD_TIMEOUT_SECONDS = _lock.LOCK_HOLD_TIMEOUT_SECONDS
LOCK_OBSERVER = _lock.LOCK_OBSERVER
LOCK_OPERATION = _lock.LOCK_OPERATION
LOCK_WAIT_TIMEOUT_SECONDS = _lock.LOCK_WAIT_TIMEOUT_SECONDS
RepoLockTimeoutError = _lock.RepoLockTimeoutError
assert_repo_lock_held = _lock.assert_repo_lock_held
git_common_dir = _lock.git_common_dir
repo_lock = _lock.repo_lock
repo_lock_path = _lock.repo_lock_path
_GitResultRunner = _diagnostics.GitResultRunner
_report_sync_failure = _diagnostics.report_sync_failure


class CommitIdentityError(subprocess.CalledProcessError):
    pass


@contextlib.contextmanager
def _uninterrupted() -> Generator[None]:
    """`atk serve`のサービスの停止は、サーバーと裏の同期の子孫の全てへSIGTERMを送る。
    rebaseの途中で止まると、人の操作なしには続けられない。 pyfltr: allow-comment(判断の理由)
    """
    if os.name != "posix":
        yield
        return
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


class DivergenceError(subprocess.CalledProcessError):
    """`conflicts`は止まった時に競合していたファイルである。
    ロックを放した後に読むと、別の操作が解いた後の状態を示す。 pyfltr: allow-comment(判断の理由)
    """

    def __init__(self, error: subprocess.CalledProcessError, *, dirty: bool, conflicts: tuple[str, ...] = ()) -> None:
        super().__init__(error.returncode, error.cmd, error.output, error.stderr)
        self.dirty = dirty
        self.conflicts = conflicts


def _keep_remote_initial_file(notes: pathlib.Path, filename: str, migration_message: str) -> bool:
    commits = _git_command.output(["rev-list", "--reverse", "--parents", "@{u}..HEAD"], notes).splitlines()
    parents = [line.split() for line in commits]
    if not parents or any(len(parts) != 2 for parts in parents):
        return False
    migration, base = parents[0]
    if _git_command.output(["log", "-1", "--format=%s", migration], notes) != migration_message:
        return False
    delta = _git_command.output(["diff-tree", "--no-commit-id", "--name-status", "-r", migration], notes)
    if delta != f"A\t{filename}" or _git_command.output(["status", "--porcelain"], notes):
        return False
    if _git_command.run(["cat-file", "-e", f"@{{u}}:{filename}"], cwd=notes, check=False, capture_output=True).returncode:
        return False
    if _git_command.run(["merge-base", "--is-ancestor", base, "@{u}"], cwd=notes, check=False).returncode:
        return False
    args = ["reset", "--merge", "@{u}"] if len(commits) == 1 else [*REBASE, "--onto", "@{u}", migration]
    _git_command.run(args, cwd=notes, check=True, capture_output=True)
    return True


PUSH_DEFERRED_MESSAGE = "commitは完了したが、別の未コミット差分があるため分岐の自動解消とpushを保留した"

_DivergenceRecovery = Callable[[pathlib.Path], bool]


class _GitRunner(Protocol):
    def __call__(self, args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None: ...


def _run_git(args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None:
    _git_command.run_quiet(args, cwd, forward_error_output=forward_error_output)


def _forward_error_output(error: subprocess.CalledProcessError) -> None:
    for output in (error.output, error.stderr):
        if isinstance(output, str) and output:
            print(output, file=sys.stderr, end="")


def _run_git_result(args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return _git_command.run(args, cwd, check=False, capture_output=True, text=True)


class _SyncAttempt(threading.local):
    def __init__(self) -> None:
        self.push_deferred: set[pathlib.Path] = set()
        self.sync_attempted = False


_SYNC_ATTEMPT = _SyncAttempt()


def has_remote(private_notes: pathlib.Path) -> bool:
    return _run_git_result(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], private_notes).returncode == 0


def _report_missing_upstream(private_notes: pathlib.Path) -> None:
    remotes = _run_git_result(["remote"], private_notes)
    if remotes.returncode == 0 and remotes.stdout.strip():
        _next_action.report(
            "注記: private-notesのupstreamが無いため、remoteと同期していない。ローカルの操作は継続する。",
            next_action=(
                f"`git -C {private_notes} branch --set-upstream-to=<remote>/<branch>`でupstreamを設定するか、"
                f"`git -C {private_notes} push -u <remote> <branch>`でbranchを送信してから同期する"
            ),
        )


def push_was_deferred(private_notes: pathlib.Path) -> bool:
    return private_notes.resolve() in _SYNC_ATTEMPT.push_deferred


def reset_sync_attempt() -> None:
    _SYNC_ATTEMPT.sync_attempted = False


def sync_attempted() -> bool:
    return _SYNC_ATTEMPT.sync_attempted


def _git_path(private_notes: pathlib.Path, name: str, *, result_runner: _GitResultRunner) -> pathlib.Path | None:
    result = result_runner(["rev-parse", "--git-path", name], private_notes)
    if result.returncode != 0 or not result.stdout.strip():
        return None
    path = pathlib.Path(result.stdout.strip())
    if not path.is_absolute():
        path = private_notes / path
    return path


def is_rebase_in_progress(
    private_notes: pathlib.Path,
    *,
    result_runner: _GitResultRunner = _run_git_result,
) -> bool:
    if not (private_notes / ".git").exists():
        return False
    for name in ("rebase-merge", "rebase-apply"):
        try:
            path = _git_path(private_notes, name, result_runner=result_runner)
        except OSError, subprocess.SubprocessError:
            path = None
        if path is not None and path.exists():
            return True
    return False


def ensure_not_rebasing(private_notes: pathlib.Path) -> None:
    if is_rebase_in_progress(private_notes) and not continue_mergeable_rebase(private_notes):
        names = "、".join(_shared_merge.conflicts(private_notes) or ())
        reason = "rebase中のため新しい更新を開始できない" + (f"（競合: {names}）" if names else "")
        raise RebaseInProgressError(reason, private_notes)
    _interrupted_save.settle(private_notes)


@_uninterrupted()
def continue_mergeable_rebase(private_notes: pathlib.Path) -> bool:
    try:
        assert_repo_lock_held(private_notes)
    except RuntimeError:
        return False
    return _shared_merge.continue_rebase(private_notes, rebasing=is_rebase_in_progress)


def finish_edited_rebase(private_notes: pathlib.Path) -> None:
    if is_rebase_in_progress(private_notes):
        assert_repo_lock_held(private_notes)
        _shared_merge.continue_rebase(private_notes, rebasing=is_rebase_in_progress, edited=True)
    ensure_not_rebasing(private_notes)


def pull(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner = _run_git,
    result_runner: _GitResultRunner = _run_git_result,
    redundant_divergence: _DivergenceRecovery | None = None,
    before_update: Callable[[], None] | None = None,
) -> None:
    try:
        _pull_impl(
            private_notes,
            run_git=run_git,
            result_runner=result_runner,
            redundant_divergence=redundant_divergence,
            before_update=before_update,
        )
    except subprocess.CalledProcessError as error:
        if not is_reported(error):
            _report_sync_failure(private_notes, "pull", error)
            mark_reported(error)
        raise
    except subprocess.TimeoutExpired as error:
        _diagnostics.report_sync_timeout(private_notes, "pull", error)
        raise


def _pull_impl(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner,
    result_runner: _GitResultRunner,
    redundant_divergence: _DivergenceRecovery | None,
    before_update: Callable[[], None] | None = None,
) -> None:
    assert_repo_lock_held(private_notes)
    ensure_not_rebasing(private_notes)
    if not has_remote(private_notes):
        _report_missing_upstream(private_notes)
        return
    if is_human_terminal():
        print(f"remoteから取得・統合して同期中: {private_notes}", file=sys.stderr, flush=True)
    run_git(["fetch"], private_notes)
    if before_update is not None:
        before_update()
    try:
        integrate_upstream(
            private_notes, run_git=run_git, result_runner=result_runner, redundant_divergence=redundant_divergence
        )
    except DivergenceError as error:
        if error.dirty:
            _forward_error_output(error)
            _diagnostics.report_divergence(private_notes, result_runner=result_runner)
        else:
            _diagnostics.report_rebase_failure(private_notes, result_runner=result_runner)
        mark_reported(error)
        raise


@_uninterrupted()
def integrate_upstream(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner = _run_git,
    result_runner: _GitResultRunner = _run_git_result,
    redundant_divergence: _DivergenceRecovery | None = None,
) -> None:
    """競合で止まったrebaseは、人が続けられるように残す。 pyfltr: allow-comment(判断の理由)"""
    assert_repo_lock_held(private_notes)
    try:
        run_git(["merge", "--ff-only", "@{u}"], private_notes, forward_error_output=False)
        return
    except subprocess.CalledProcessError as error:
        merge_error = error
    try:
        diverged = _history_has_diverged(private_notes, run_git=run_git)
    except subprocess.CalledProcessError:
        diverged = False
    if not diverged:
        _forward_error_output(merge_error)
        raise merge_error
    if _recover_matching_tree_divergence(private_notes, run_git=run_git, result_runner=result_runner):
        return
    if is_worktree_dirty(private_notes, result_runner=result_runner):
        raise DivergenceError(merge_error, dirty=True)
    if redundant_divergence is not None and redundant_divergence(private_notes):
        run_git(["-c", "submodule.recurse=false", "reset", "--keep", "@{u}"], private_notes)
        return
    try:
        if not _keep_remote_initial_file(
            private_notes, _config_settings.SHARED_SETTINGS_FILENAME, _config_settings.SHARED_SETTINGS_MIGRATION_MESSAGE
        ):
            run_git([*REBASE, "@{u}"], private_notes, forward_error_output=False)
    except subprocess.CalledProcessError as error:
        if not is_rebase_in_progress(private_notes):
            _forward_error_output(error)
            raise
        if not _shared_merge.continue_rebase(private_notes, rebasing=is_rebase_in_progress):
            _forward_error_output(error)
            conflicts = tuple(_shared_merge.conflicts(private_notes) or ())
            raise DivergenceError(error, dirty=False, conflicts=conflicts) from None


def _is_ancestor(
    older: str,
    newer: str,
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner,
) -> bool:
    try:
        run_git(["merge-base", "--is-ancestor", older, newer], private_notes)
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return False
        raise
    return True


def _history_has_diverged(private_notes: pathlib.Path, *, run_git: _GitRunner) -> bool:
    local_is_ancestor = _is_ancestor("HEAD", "@{u}", private_notes, run_git=run_git)
    remote_is_ancestor = _is_ancestor("@{u}", "HEAD", private_notes, run_git=run_git)
    return not local_is_ancestor and not remote_is_ancestor


def is_worktree_dirty(
    private_notes: pathlib.Path,
    *,
    paths: Iterable[str] | None = None,
    result_runner: _GitResultRunner = _run_git_result,
) -> bool:
    args = ["status", "--porcelain"]
    if paths is not None:
        args.extend(("--", *paths))
    result = result_runner(args, private_notes)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, _git_command.command_line(args), result.stdout, result.stderr)
    return bool(result.stdout.strip())


def pending_commit_count(
    private_notes: pathlib.Path,
    *,
    result_runner: _GitResultRunner = _run_git_result,
) -> int | None:
    if not has_remote(private_notes):
        return 0
    result = result_runner(["rev-list", "--count", "@{u}..HEAD"], private_notes)
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def _recover_matching_tree_divergence(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner,
    result_runner: _GitResultRunner,
) -> bool:
    result = result_runner(["diff", "--quiet", "HEAD", "@{u}"], private_notes)
    if result.returncode != 0:
        return False
    run_git(["reset", "--soft", "@{u}"], private_notes)
    return True


def push_pending_commits(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner = _run_git,
    result_runner: _GitResultRunner = _run_git_result,
    redundant_divergence: _DivergenceRecovery | None = None,
) -> int | None:
    _SYNC_ATTEMPT.push_deferred.discard(private_notes.resolve())
    try:
        return _push_pending_commits_impl(
            private_notes,
            run_git=run_git,
            result_runner=result_runner,
            redundant_divergence=redundant_divergence,
        )
    except subprocess.CalledProcessError as error:
        if not is_reported(error):
            _report_sync_failure(private_notes, "push", error)
            mark_reported(error)
        raise
    except subprocess.TimeoutExpired as error:
        _diagnostics.report_sync_timeout(private_notes, "push", error)
        raise


_REMOTE_PUSH_RETRY_DELAYS = (2.0, 4.0, 8.0)
_ROLLBACK_RESERVE_SECONDS = 5.0
_GIT_COLOR = re.compile(r"\x1b\[[0-9;]*m")


def _refusals(error: subprocess.CalledProcessError) -> list[str]:
    if not isinstance(error.stderr, str):
        return []
    lines = (_GIT_COLOR.sub("", raw).strip() for raw in error.stderr.splitlines())
    return [line for line in lines if line.startswith("! ")]


def _remote_refused(error: subprocess.CalledProcessError) -> bool:
    refusals = _refusals(error)
    return bool(refusals) and all(line.startswith("! [remote rejected] ") for line in refusals)


def push_refused(error: subprocess.CalledProcessError) -> bool:
    refusals = _refusals(error)
    return bool(refusals) and all(line.startswith(("! [rejected] ", "! [remote rejected] ")) for line in refusals)


def upstream_advanced(private_notes: pathlib.Path, *, run_git: _GitRunner = _run_git) -> bool:
    run_git(["fetch"], private_notes, forward_error_output=False)
    return not _is_ancestor("@{u}", "HEAD", private_notes, run_git=run_git)


def push_with_retry(
    push: Callable[[], None],
    advanced: Callable[[], bool],
    integrate: Callable[[], bool],
    delivered: Callable[[], bool],
    *,
    wait: Callable[[float, subprocess.CalledProcessError], None] | None = None,
) -> None:
    """拒否の理由の文言は判定に使わない。
    同じ競合でもGitの版とホスティングで文言が違い、一覧では漏れるためである。 pyfltr: allow-comment(判断の理由)
    """
    try:
        push()
        return
    except subprocess.CalledProcessError as error:
        original = error
    remaining = _git_command.remaining_timeout()
    if remaining is None or remaining > _ROLLBACK_RESERVE_SECONDS:
        scope = (
            contextlib.nullcontext() if remaining is None else _git_command.timeout_scope(remaining - _ROLLBACK_RESERVE_SECONDS)
        )
        with scope:
            if _retry_push(original, push, advanced, integrate, delivered, wait=wait):
                return
    _forward_error_output(original)
    raise original from None


def _retry_push(
    original: subprocess.CalledProcessError,
    push: Callable[[], None],
    advanced: Callable[[], bool],
    integrate: Callable[[], bool],
    delivered: Callable[[], bool],
    *,
    wait: Callable[[float, subprocess.CalledProcessError], None] | None = None,
) -> bool:
    error = original
    for delay in (*_REMOTE_PUSH_RETRY_DELAYS, None):
        try:
            if advanced():
                if delay is None:
                    return False
                if not integrate():
                    return True
            elif push_refused(error) and delivered():
                return True
            elif delay is not None and _remote_refused(error):
                remaining = _git_command.remaining_timeout()
                if remaining is not None and remaining <= delay:
                    return False
                if wait is None:
                    time.sleep(delay)
                else:
                    wait(delay, error)
            else:
                return False
            push()
        except subprocess.CalledProcessError as next_error:
            if is_reported(next_error) or isinstance(next_error, DivergenceError):
                raise
            error = next_error
        except subprocess.TimeoutExpired:
            return False
        else:
            return True
    return False


def _push_pending_commits_impl(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner,
    result_runner: _GitResultRunner,
    redundant_divergence: _DivergenceRecovery | None,
) -> int | None:
    assert_repo_lock_held(private_notes)
    ensure_not_rebasing(private_notes)
    if not has_remote(private_notes):
        _report_missing_upstream(private_notes)
        return 0
    if is_human_terminal():
        print(f"remoteへ送信して同期中: {private_notes}", file=sys.stderr, flush=True)
    count = pending_commit_count(private_notes, result_runner=result_runner)
    _SYNC_ATTEMPT.sync_attempted = True

    def integrate() -> bool:
        nonlocal count
        try:
            integrate_upstream(
                private_notes, run_git=run_git, result_runner=result_runner, redundant_divergence=redundant_divergence
            )
        except DivergenceError as error:
            count = 0
            if not error.dirty:
                _diagnostics.report_rebase_failure(private_notes, result_runner=result_runner)
                mark_reported(error)
                raise
            _report_deferred_push(private_notes, result_runner=result_runner)
            return False
        count = pending_commit_count(private_notes, result_runner=result_runner)
        return count != 0

    push_with_retry(
        lambda: run_git(["push"], private_notes, forward_error_output=False),
        lambda: upstream_advanced(private_notes, run_git=run_git),
        integrate,
        lambda: remote_contains_head(private_notes, run_git=run_git),
    )
    return count


def _report_deferred_push(private_notes: pathlib.Path, *, result_runner: _GitResultRunner) -> None:
    count = pending_commit_count(private_notes, result_runner=result_runner)
    count_text = "取得できない" if count is None else f"{count}件"
    _outcome.report_warning(
        f"{PUSH_DEFERRED_MESSAGE}。未push commit: {count_text}\n"
        + _diagnostics.divergence_details(private_notes, result_runner=result_runner),
        next_action=_diagnostics.push_deferred_next_action(private_notes),
    )
    _SYNC_ATTEMPT.push_deferred.add(private_notes.resolve())


def _target_has_staged_changes(
    private_notes: pathlib.Path,
    paths: list[str],
    *,
    result_runner: _GitResultRunner,
) -> bool | None:
    if not (private_notes / ".git").exists():
        return None
    try:
        result = result_runner(["diff", "--cached", "--quiet", "--", *paths], private_notes)
    except OSError, subprocess.SubprocessError:
        return None
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        return True
    if result.returncode == 128:
        return None
    raise subprocess.CalledProcessError(
        result.returncode,
        _git_command.command_line(["diff", "--cached", "--quiet", "--", *paths]),
        result.stdout,
        result.stderr,
    )


def _usable_pathspecs(
    private_notes: pathlib.Path,
    paths: list[str],
    *,
    result_runner: _GitResultRunner,
) -> list[str]:
    if not (private_notes / ".git").exists():
        return paths
    usable: list[str] = []
    for relative in paths:
        candidate = private_notes / relative
        if candidate.exists():
            if candidate.is_dir() and not any(candidate.iterdir()):
                result = result_runner(["ls-files", "--", relative], private_notes)
                if result.returncode != 0 or not result.stdout.strip():
                    continue
            usable.append(relative)
            continue
        result = result_runner(["ls-files", "--error-unmatch", "--", relative], private_notes)
        if result.returncode == 0:
            usable.append(relative)
        elif result.returncode != 1:
            raise subprocess.CalledProcessError(
                result.returncode,
                _git_command.command_line(["ls-files", "--error-unmatch", "--", relative]),
                result.stdout,
                result.stderr,
            )
    return usable


def commit_and_push(
    private_notes: pathlib.Path,
    message: str,
    rel_paths: Iterable[str],
    *,
    skip_push: bool = False,
    diagnose_commit_identity: bool = False,
    run_git: _GitRunner = _run_git,
    result_runner: _GitResultRunner = _run_git_result,
    push_pending_fn: Callable[[pathlib.Path], int | None] | None = None,
) -> int | None:
    assert_repo_lock_held(private_notes)
    ensure_not_rebasing(private_notes)
    paths = list(dict.fromkeys(rel_paths))
    push_fn = push_pending_fn or (lambda path: push_pending_commits(path, run_git=run_git, result_runner=result_runner))
    if not paths:
        if not skip_push:
            return push_fn(private_notes)
        return 0
    stage_paths = _usable_pathspecs(private_notes, paths, result_runner=result_runner)
    if not stage_paths:
        if not skip_push:
            return push_fn(private_notes)
        return 0
    run_git(["add", "--all", "--", *stage_paths], private_notes)
    staged = _target_has_staged_changes(private_notes, stage_paths, result_runner=result_runner)
    if staged is False:
        if not skip_push:
            return push_fn(private_notes)
        return 0
    try:
        run_git(
            ["commit", "-m", message, "--", *stage_paths],
            private_notes,
            forward_error_output=not diagnose_commit_identity,
        )
    except subprocess.CalledProcessError as error:
        if not diagnose_commit_identity:
            raise
        if any(
            result_runner(["var", identity], private_notes).returncode != 0
            for identity in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT")
        ):
            raise CommitIdentityError(error.returncode, error.cmd) from None
        _forward_error_output(error)
        raise
    _SYNC_ATTEMPT.sync_attempted = True
    if skip_push:
        return 0
    return push_fn(private_notes)


def remote_contains_head(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner = _run_git,
) -> bool:
    return _is_ancestor("HEAD", "@{u}", private_notes, run_git=run_git)


_repo_lock = repo_lock
