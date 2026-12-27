"""プルとプッシュの失敗も呼び出し元の実行主体が次の操作を決められる必要があるため、失敗理由を示すgitの出力に続けて、本モジュ
ールが確認コマンドと再実行の手順を出力する。
前提条件の確認と失敗時の復元は、その操作が書き込む対象パスへ限定する。
共有Git作業コピーへ複数の実行主体が並行して書き込むため、リポジトリ全体を対象とする前提と復元は他の主体の成果を壊すか、その
操作を恒常的に成立させなくする。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import hashlib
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

from agent_toolkit._atk import git_sync_diagnostics as _diagnostics
from agent_toolkit._atk import git_sync_lock as _lock
from agent_toolkit._atk import interrupted_save as _interrupted_save
from agent_toolkit._atk import notes_merge as _notes_merge
from agent_toolkit._atk.detached_commit import Upstream
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import state_paths
from agent_toolkit._git import command as _git_command

GIT_TIMEOUT_NEXT_ACTION = _diagnostics.GIT_TIMEOUT_NEXT_ACTION
ClaimRefusedError = _diagnostics.ClaimRefusedError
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
repo_lock = _lock.repo_lock
repo_lock_path = _lock.repo_lock_path
_GitResultRunner = _diagnostics.GitResultRunner
_report_sync_failure = _diagnostics.report_sync_failure


class CommitIdentityError(subprocess.CalledProcessError):
    pass


@contextlib.contextmanager
def _uninterrupted() -> Generator[None]:
    """`atk serve`のサービスの停止は、サーバーと裏の同期の子孫の全てへSIGTERMを送る。
    作業ツリーの更新の途中で止まると、書きかけのファイルが残る。 pyfltr: allow-comment(判断の理由)
    """
    if os.name != "posix":
        yield
        return
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


class UnsavedChangesError(subprocess.CalledProcessError):
    def __init__(self, error: subprocess.CalledProcessError, overlap: _diagnostics.Overlap) -> None:
        super().__init__(error.returncode, error.cmd, error.output, error.stderr)
        self.overlap = overlap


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
        self.displaced: dict[str, str] = {}


_SYNC_ATTEMPT = _SyncAttempt()


class SharingUndecidedError(_next_action.ActionableError):
    def __init__(self, reason: str, *, next_action: str, untracked: Upstream | None = None) -> None:
        super().__init__(reason, next_action=next_action)
        self.untracked = untracked


_BRANCHES = "refs/heads/"
_UNSENT_RECHECK_SECONDS = 30.0


def sharing(private_notes: pathlib.Path) -> Upstream | SharingUndecidedError | None:
    """共有しないならNone、共有するなら送受信先、決められないなら理由と戻し方を、通信せずに返す。

    決められない時に「共有しない」と答えると、変更が共有先へ届かないまま成功になる。 pyfltr: allow-comment(判断の理由)
    """
    decided = _local_sharing(private_notes)
    if isinstance(decided, SharingUndecidedError) and decided.untracked and _unsent_record(private_notes).exists():
        return None
    return decided


def resolve_sharing(private_notes: pathlib.Path) -> Upstream | SharingUndecidedError | None:
    """追跡先のrefを消すとその履歴も消え、一度も送信していない状態と手元では見分けられないため、その時だけ共有先に聞く。
    pyfltr: allow-comment(外部制約)
    """
    decided = _local_sharing(private_notes)
    if decided is None:
        return None
    unsent = _unsent_record(private_notes)
    if not isinstance(decided, SharingUndecidedError):
        unsent.unlink(missing_ok=True)
        return decided
    if decided.untracked is None:
        return decided
    with contextlib.suppress(FileNotFoundError):
        if 0 <= time.time() - unsent.stat().st_mtime < _UNSENT_RECHECK_SECONDS:
            return None
    remote, ref = decided.untracked.remote, decided.untracked.ref
    try:
        sent = _git_command.output(["ls-remote", "--refs", "--", remote, ref], private_notes)
    except (OSError, subprocess.SubprocessError) as error:
        if unsent.exists():
            return None
        return _undecided(
            private_notes,
            f"追跡先のrefが無く、共有先に聞けない: {error}",
            next_action=_diagnostics.unreachable_next_action(private_notes, remote),
        )
    if sent:
        unsent.unlink(missing_ok=True)
        return decided
    unsent.parent.mkdir(parents=True, exist_ok=True)
    unsent.touch()
    return None


def _unsent_record(private_notes: pathlib.Path) -> pathlib.Path:
    return sync_path(private_notes).with_suffix(".unsent")


def _local_sharing(private_notes: pathlib.Path) -> Upstream | SharingUndecidedError | None:
    try:
        decided = _read_sharing(private_notes)
        if isinstance(decided, SharingUndecidedError) and not _git_command.output(["remote"], private_notes):
            return None
        return decided
    except (OSError, subprocess.SubprocessError) as error:
        if not (private_notes / ".git").exists():
            return None
        return _unreadable(private_notes, error)


def _undecided(
    private_notes: pathlib.Path, cause: str, *, next_action: str, untracked: Upstream | None = None
) -> SharingUndecidedError:
    return SharingUndecidedError(
        f"private-notesの共有先を決められない（{cause}）: {private_notes}", next_action=next_action, untracked=untracked
    )


def _unreadable(private_notes: pathlib.Path, error: Exception) -> SharingUndecidedError:
    return _undecided(
        private_notes, f"`git`で調べられない: {error}", next_action=_diagnostics.unreadable_next_action(private_notes)
    )


def _read_sharing(private_notes: pathlib.Path) -> Upstream | SharingUndecidedError | None:
    # HEADを2回読むと、間に人がブランチへ戻した時に、離れた状態とブランチの状態が混ざる。 pyfltr: allow-comment(判断の理由)
    branch = _git_command.query(["symbolic-ref", "--quiet", "HEAD"], private_notes, absent=(1,))
    # 消えた追跡先は`%(upstream:track)`にも出るが、表示の言語で変わる。 pyfltr: allow-comment(外部制約)
    listed = _git_command.output(
        [
            "for-each-ref",
            "--format=%(refname)%09%(upstream:remotename)%09%(upstream:remoteref)%09%(upstream)",
            _BRANCHES,
            "refs/remotes/",
        ],
        private_notes,
    )
    refs = {name: upstream for name, *upstream in (line.split("\t") for line in listed.splitlines())}
    if branch is None:
        branches = [name.removeprefix(_BRANCHES) for name in refs if name.startswith(_BRANCHES)]
        return _undecided(
            private_notes,
            "HEADがブランチから離れている",
            next_action=_diagnostics.rebase_next_action(private_notes)
            if is_rebase_in_progress(private_notes)
            else _diagnostics.detached_next_action(private_notes, branches[0] if len(branches) == 1 else "<branch>"),
        )
    branch = branch.strip()
    remote, ref, tracking = refs.get(branch) or ("", "", "")
    if not remote:
        return None
    if remote == ".":
        return _undecided(
            private_notes,
            "追跡先がリモートのブランチでない",
            next_action=_diagnostics.local_upstream_next_action(private_notes),
        )
    target = Upstream(remote, ref, tracking)
    if tracking not in refs:
        return _undecided(
            private_notes,
            f"設定した追跡先のrefが無い: {tracking or ref}",
            next_action=_diagnostics.untracked_next_action(private_notes, remote, branch.removeprefix(_BRANCHES)),
            untracked=target,
        )
    return target


def sharing_target(private_notes: pathlib.Path) -> Upstream | None:
    decided = resolve_sharing(private_notes)
    if isinstance(decided, SharingUndecidedError):
        raise decided
    return decided


def report_undecided(error: SharingUndecidedError) -> None:
    _next_action.report(f"注記: {error.reason}。手元の内容で続ける。", next_action=error.next_action)


@contextlib.contextmanager
def continue_undecided() -> Generator[None]:
    """手元の内容を読むだけの操作で使う。 pyfltr: allow-comment(判断の理由)"""
    try:
        yield
    except SharingUndecidedError as error:
        report_undecided(error)


def _report_missing_upstream(private_notes: pathlib.Path) -> None:
    remotes = _run_git_result(["remote"], private_notes)
    if remotes.returncode == 0 and remotes.stdout.strip():
        _next_action.report(
            "注記: private-notesのupstreamが無いため、リモートと同期していない。ローカルの操作は継続する。",
            next_action=(
                f"`git -C {private_notes} branch --set-upstream-to=<remote>/<branch>`でupstreamを設定するか、"
                f"`git -C {private_notes} push -u <remote> <branch>`でブランチを送信してから同期する"
            ),
        )


def push_was_deferred(private_notes: pathlib.Path) -> bool:
    return private_notes.resolve() in _SYNC_ATTEMPT.push_deferred


def is_rebase_in_progress(private_notes: pathlib.Path) -> bool:
    if not (private_notes / ".git").exists():
        return False
    paths = _git_command.output(["rev-parse", "--git-path", "rebase-merge", "--git-path", "rebase-apply"], private_notes)
    return any((private_notes / path).exists() for path in paths.splitlines() if path)


def ensure_not_rebasing(private_notes: pathlib.Path) -> None:
    """同期は`git rebase`を使わないため、途中のリベースは旧バージョンか人の操作が残したもので、直しかけの内容があり得る。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        rebasing = is_rebase_in_progress(private_notes)
    except (OSError, subprocess.SubprocessError) as error:
        raise _unreadable(private_notes, error) from error
    if rebasing:
        raise RebaseInProgressError("リベース中のため新しい更新を開始できない", private_notes)
    _interrupted_save.settle(private_notes)


def sync_path(notes: pathlib.Path) -> pathlib.Path:
    key = hashlib.sha256(os.fsencode(notes.resolve())).hexdigest()
    return state_paths.state_dir() / "wi-sync" / key


def record_pull(notes: pathlib.Path) -> None:
    path = sync_path(notes).with_suffix(".received")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def pull(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner = _run_git,
    result_runner: _GitResultRunner = _run_git_result,
    before_update: Callable[[], None] | None = None,
    fetch_timeout: float | None = None,
    progress: str | None = None,
) -> bool:
    try:
        return _pull_impl(
            private_notes,
            run_git=run_git,
            result_runner=result_runner,
            before_update=before_update,
            fetch_timeout=fetch_timeout,
            progress=progress,
        )
    except subprocess.CalledProcessError as error:
        if not is_reported(error):
            _report_sync_failure(private_notes, "プル", error)
            mark_reported(error)
        raise
    except subprocess.TimeoutExpired as error:
        _diagnostics.report_sync_timeout(private_notes, "プル", error)
        raise


def _pull_impl(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner,
    result_runner: _GitResultRunner,
    before_update: Callable[[], None] | None = None,
    fetch_timeout: float | None = None,
    progress: str | None = None,
) -> bool:
    assert_repo_lock_held(private_notes)
    ensure_not_rebasing(private_notes)
    if sharing_target(private_notes) is None:
        _report_missing_upstream(private_notes)
        return False
    if is_human_terminal():
        print(f"{progress or 'リモートから取得・統合して同期中'}: {private_notes}", file=sys.stderr, flush=True)
    # 取り込みまで短い期限に含めると、作業ツリーを書き換える途中で止まりうる。 pyfltr: allow-comment(判断の理由)
    with contextlib.nullcontext() if fetch_timeout is None else _git_command.timeout_scope(fetch_timeout):
        run_git(["fetch"], private_notes)
    if before_update is not None:
        before_update()
    try:
        integrate_upstream(private_notes, run_git=run_git, result_runner=result_runner)
        record_pull(private_notes)
        return True
    except UnsavedChangesError as error:
        _diagnostics.report_unsaved_changes(private_notes, error.overlap, result_runner=result_runner)
        mark_reported(error)
        raise


@_uninterrupted()
def integrate_upstream(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner = _run_git,
    result_runner: _GitResultRunner = _run_git_result,
    refuse: Iterable[str] = (),
) -> None:
    """未保存の変更は、共有先で変わったファイルと重ならない限り、そのまま残して進める。

    `refuse`のパスのWIで、手元の変更が共有先の変更と重なって成立しない時は、何も変えずに断る。
    pyfltr: allow-comment(判断の理由)
    """
    assert_repo_lock_held(private_notes)
    try:
        run_git(
            ["merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "@{u}"], private_notes, forward_error_output=False
        )
        return
    except subprocess.CalledProcessError as error:
        merge_error = error
    try:
        diverged = _history_has_diverged(private_notes, run_git=run_git)
    except subprocess.CalledProcessError:
        diverged = False
    if not diverged:
        if overlap := _diagnostics.unsaved_overlap(private_notes, "@{u}", result_runner=result_runner):
            raise UnsavedChangesError(merge_error, overlap)
        _forward_error_output(merge_error)
        raise merge_error
    if _recover_matching_tree_divergence(private_notes, run_git=run_git, result_runner=result_runner):
        return
    replayed = _notes_merge.replay(private_notes)
    if lost := _owners(refuse) & replayed.displaced.keys():
        raise _next_action.ActionableError(
            f"送信の間に別の場所で変更されたため、今回の変更を取り消した: {'、'.join(sorted(lost))}",
            next_action="`atk wi show <WI>`で最新の内容を読んでから、同じ操作をやり直す",
        )
    branch = _git_command.output(["branch", "--show-current"], private_notes)
    try:
        run_git(
            ["switch", "--no-track", "--no-recurse-submodules", "--no-overwrite-ignore", "-C", branch, replayed.head],
            private_notes,
            forward_error_output=False,
        )
    except subprocess.CalledProcessError as error:
        if overlap := _diagnostics.unsaved_overlap(private_notes, replayed.head, result_runner=result_runner):
            raise UnsavedChangesError(error, overlap) from None
        _forward_error_output(error)
        raise
    replayed.report()
    _SYNC_ATTEMPT.displaced |= replayed.displaced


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
    return bool(unsaved_paths(private_notes, paths=paths, result_runner=result_runner))


_MANAGED = re.compile(
    r"(?:\d{4}/\d{2}|attachments|plans|process-loop|review-eval|wi-archive"
    r"|(?:(?:feedback|tbd)/)?(?:inbox|planning|processing|hold|adopted|rejected))/.+"
    r"|atk-[^/]+(?:/.+)?|research-subscriptions\.json",
    re.DOTALL,
)


def unsaved_paths(
    private_notes: pathlib.Path,
    *,
    paths: Iterable[str] | None = None,
    result_runner: _GitResultRunner = _run_git_result,
) -> list[str]:
    """`atk`が書かない場所の未追跡のファイルは、同期を妨げず、コミットもしない。 pyfltr: allow-comment(判断の理由)"""
    args = ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"]
    if paths is not None:
        args.extend(("--", *paths))
    result = result_runner(args, private_notes)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, _git_command.command_line(args), result.stdout, result.stderr)
    rows = [(row[:2], row[3:]) for row in result.stdout.split("\0") if row]
    return [
        name for status, name in rows if status != "??" or _MANAGED.fullmatch(name) and "__pycache__" not in name.split("/")
    ]


def pending_commit_count(
    private_notes: pathlib.Path,
    *,
    result_runner: _GitResultRunner = _run_git_result,
) -> int | None:
    decided = sharing(private_notes)
    if decided is None:
        return 0
    if isinstance(decided, SharingUndecidedError):
        return None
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
) -> int | None:
    _SYNC_ATTEMPT.push_deferred.discard(private_notes.resolve())
    try:
        return _push_pending_commits_impl(
            private_notes,
            run_git=run_git,
            result_runner=result_runner,
        )
    except subprocess.CalledProcessError as error:
        if not is_reported(error):
            _report_sync_failure(private_notes, "プッシュ", error)
            mark_reported(error)
        raise
    except subprocess.TimeoutExpired as error:
        _diagnostics.report_sync_timeout(private_notes, "プッシュ", error)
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
    同じ競合でもGitのバージョンとホスティングで文言が違い、一覧では漏れるためである。 pyfltr: allow-comment(判断の理由)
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
            if is_reported(next_error) or isinstance(next_error, UnsavedChangesError):
                raise
            error = next_error
        except subprocess.TimeoutExpired:
            return False
        else:
            return True
    return False


@contextlib.contextmanager
def rollback_reserved() -> Generator[None]:
    remaining = _git_command.remaining_timeout()
    if remaining is None:
        yield
        return
    with _git_command.timeout_scope(max(remaining - _ROLLBACK_RESERVE_SECONDS, 0.001)):
        yield


def retry_claim[T](claim: Callable[[], T]) -> T:
    """`claim`は、同期と着手できるかの判定から毎回やり直す。
    取り消した着手のコミットを送り直すと、別の場所の変更で崩れた判定のまま着手するためである。
    待つ間に他の操作を止めないよう、ロックの外で呼ぶ。 pyfltr: allow-comment(判断の理由)
    """
    for delay in _REMOTE_PUSH_RETRY_DELAYS:
        try:
            return claim()
        except ClaimRefusedError as error:
            if _remote_refused(error):
                time.sleep(delay)
    return claim()


def _push_pending_commits_impl(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner,
    result_runner: _GitResultRunner,
) -> int | None:
    assert_repo_lock_held(private_notes)
    ensure_not_rebasing(private_notes)
    if sharing_target(private_notes) is None:
        _report_missing_upstream(private_notes)
        return 0
    if is_human_terminal():
        print(f"リモートへ送信して同期中: {private_notes}", file=sys.stderr, flush=True)
    count = pending_commit_count(private_notes, result_runner=result_runner)

    def integrate() -> bool:
        nonlocal count
        try:
            integrate_upstream(private_notes, run_git=run_git, result_runner=result_runner)
        except UnsavedChangesError as error:
            count = 0
            _diagnostics.report_unsaved_changes(private_notes, error.overlap, result_runner=result_runner, deferred=True)
            _SYNC_ATTEMPT.push_deferred.add(private_notes.resolve())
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


def index_update_refused(error: subprocess.CalledProcessError) -> bool:
    command = error.cmd
    return 0 < error.returncode <= 255 and isinstance(command, list) and command[:2] in (["git", "add"], ["git", "commit"])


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
    # 前回のコミットが失敗すると、消したファイルはインデックスにも残らず、`git add`の対象にならない。
    # pyfltr: allow-comment(判断の理由)
    removed = [
        path
        for path in paths
        if path not in stage_paths and _target_has_staged_changes(private_notes, [path], result_runner=result_runner)
    ]
    journal = _lock.journal_for(private_notes)
    if journal is not None:
        journal.before_add()

    @contextlib.contextmanager
    def update_index() -> Generator[None]:
        if journal is None or not journal.changes:
            yield
            return
        try:
            with _git_command.index_update_scope(journal.update_index):
                yield
        except subprocess.CalledProcessError as error:
            # 通常の拒否なら全件を残して「atk wi commit」で再試行し、強制終了なら次の操作で復旧する。
            # pyfltr: allow-comment(判断の理由)
            if index_update_refused(error):
                journal.finish()
            raise

    if stage_paths:
        with update_index():
            run_git(["add", "--all", "--", *stage_paths], private_notes)
    stage_paths += removed
    if not stage_paths:
        if not skip_push:
            return push_fn(private_notes)
        return 0
    staged = _target_has_staged_changes(private_notes, stage_paths, result_runner=result_runner)
    if staged is False:
        if not skip_push:
            return push_fn(private_notes)
        return 0
    try:
        with update_index():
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
    if journal is not None:
        journal.finish()
    if skip_push:
        return 0
    with undisplaced(paths):
        return push_fn(private_notes)


def _owners(paths: Iterable[str]) -> set[str]:
    targets = [pathlib.PurePath(path) for path in paths]
    return {name for path in targets for name in (path.as_posix(), path.name, f"{path.parent.name}.md")}


class DisplacedError(_next_action.ActionableError):
    pass


@contextlib.contextmanager
def undisplaced(paths: Iterable[str]) -> Generator[None]:
    """送信の間に別の場所の変更と重なり、今回の変更が写しへ移ったら、操作の成功として返さない。
    pyfltr: allow-comment(判断の理由)
    """
    _SYNC_ATTEMPT.displaced.clear()
    yield
    if lost := sorted(_owners(paths) & _SYNC_ATTEMPT.displaced.keys()):
        raise DisplacedError(
            f"別の場所での変更と重なり、今回の変更は共有先で成立していない: {'、'.join(lost)}",
            next_action="。".join(dict.fromkeys(_SYNC_ATTEMPT.displaced[name] for name in lost))
            + "。その後、要る操作をやり直す",
        )


def remote_contains_head(
    private_notes: pathlib.Path,
    *,
    run_git: _GitRunner = _run_git,
) -> bool:
    return _is_ancestor("HEAD", "@{u}", private_notes, run_git=run_git)
