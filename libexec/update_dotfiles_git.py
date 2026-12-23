"""update_dotfilesのGit所有・index保護と競合回復。"""

import contextlib
import functools
import os
import pathlib
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from types import FrameType
from typing import Self

import update_dotfiles_pager_wait
import update_dotfiles_process
import update_dotfiles_runtime
import update_dotfiles_stashing
from agent_toolkit._git import stale_lock

from pytools._internal import sync_report


def _scan_git_processes() -> stale_lock.ProcessScan:
    git_dir = update_dotfiles_process.git_value("rev-parse", "--absolute-git-dir")
    if git_dir is None:
        return stale_lock.ProcessScan((), True)
    return stale_lock.scan_git_processes(
        stale_lock.Target(pathlib.Path(git_dir).resolve()),
        probe_cwd=update_dotfiles_runtime.DOTFILES_ROOT,
        base_env=update_dotfiles_runtime.child_env,
    )


def _git_state_operation() -> str | bool:
    for name in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer"):
        path = update_dotfiles_process.git_value("rev-parse", "--git-path", name)
        if path is None:
            return True
        candidate = pathlib.Path(path)
        if not candidate.is_absolute():
            candidate = update_dotfiles_runtime.DOTFILES_ROOT / candidate
        if candidate.exists():
            return name
    return False


_last_exemption: frozenset[int] = frozenset()
"""直前の走査で外したPID。同じ組を待つ間に同じ記録を繰り返さないため、変わった時だけ記録する。  pyfltr: allow-comment"""


def _scan_blocking_git_processes() -> stale_lock.ProcessScan:
    """Git更新の開始を待たせるgit。表示の終了待ちだけが残った`git branch`を除く。  pyfltr: allow-comment"""
    global _last_exemption
    scan = _scan_git_processes()
    exempt = update_dotfiles_pager_wait.finished_branch_listings(scan.processes, base_env=update_dotfiles_runtime.child_env)
    changed, _last_exemption = exempt != _last_exemption, exempt
    if not exempt:
        return scan
    if changed:
        pids = "、".join(str(pid) for pid in sorted(exempt))
        update_dotfiles_runtime.logger.info("表示の終了待ちだけが残ったgit branchを待機対象から外します: PID %s", pids)
    return stale_lock.ProcessScan(tuple(process for process in scan.processes if process.pid not in exempt), scan.indeterminate)


def _any_git_operation() -> str | bool:
    """標準ロックの回収判定に使う。表示待ちのgitも含め、全ての関連gitを数える。  pyfltr: allow-comment"""
    state = _git_state_operation()
    if state:
        return state
    scan = _scan_git_processes()
    return bool(scan.processes) or scan.indeterminate


def _git_operation_in_progress() -> str | bool:
    state = _git_state_operation()
    if state:
        return state
    scan = _scan_blocking_git_processes()
    return bool(scan.processes) or scan.indeterminate


_PROCESS_EXIT_GRACE_SECONDS = 2.0
"""ロック取得後に、直前のロック保持者のgitが終了するまで待つ秒数。

gitはロックを解放してからプロセスが終了するため、取得直後の走査にはまだ生存中として現れうる。
操作状態（merge・rebaseなど）は終了を待たず、この猶予の対象にしない。
"""


def _git_operation_after_lock() -> str | bool:
    """ロック取得後の`_git_operation_in_progress`。直前の保持者の終了だけを短時間待つ。"""
    deadline = time.monotonic() + _PROCESS_EXIT_GRACE_SECONDS
    while True:
        operation = _git_operation_in_progress()
        if not operation or isinstance(operation, str) or time.monotonic() >= deadline:
            return operation
        time.sleep(0.05)


_PROCESS_POLL_SECONDS = 0.25


def _wait_for_git_processes(deadline: float) -> str | bool:
    """`git fetch`が残す`git gc --auto`など、ロックを持たないgitは待てば終わるため期限まで待つ。  pyfltr: allow-comment"""
    announced = False
    while True:
        state = _git_state_operation()
        if state:
            return state
        scan = _scan_blocking_git_processes()
        if scan.indeterminate:
            return True
        if not scan.processes:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        if not announced:
            names = "、".join(f"{process.name}（PID {process.pid}）" for process in scan.processes)
            message = f"ロックを持たない実行中のgitの終了を待っています（最大{remaining:.0f}秒）: {names}"
            update_dotfiles_runtime.logger.info(message)
            print(message, file=sys.stderr, flush=True)
            announced = True
        time.sleep(min(_PROCESS_POLL_SECONDS, remaining))


def skip_message(reason: str, operation: str | bool, action: str | None) -> str:
    commands = {
        "MERGE_HEAD": "merge",
        "rebase-merge": "rebase",
        "rebase-apply": "rebase",
        "CHERRY_PICK_HEAD": "cherry-pick",
        "REVERT_HEAD": "revert",
    }
    command = commands.get(operation) if isinstance(operation, str) else None
    if action is None and command:
        action = (
            f"git statusで進行中の操作を確認し、git {command} --continueで完了するか、"
            f"git {command} --abortで中止してからupdate-dotfilesを再実行してください。"
        )
    elif action is None and operation == "sequencer":
        action = (
            "git statusで進行中の操作を確認し、git cherry-pickまたはgit revertの"
            "--continueで完了するか、同じ操作の--abortで中止してからupdate-dotfilesを再実行してください。"
        )
    elif action is None:
        action = "進行中のGit操作が終了してからupdate-dotfilesを再実行してください。"
    return f"{reason}のためGit更新は未完了です。{action}"


def _skip_git_update(reason: str, operation: str | bool = False, *, action: str | None = None) -> int:
    """未完了の理由と再試行契機をすべての診断先へ残す。"""
    update_dotfiles_runtime.current_stage_title = "Git更新の所有確認"
    message = skip_message(reason, operation, action)
    update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(message)
    update_dotfiles_runtime.logger.warning(message)
    print(message, file=sys.stderr)
    return 1


_TERMINATION_SIGNALS = (signal.SIGTERM, *((signal.SIGHUP,) if hasattr(signal, "SIGHUP") else ()))


@contextlib.contextmanager
def _signal_handlers(
    signals: tuple[signal.Signals, ...], handler: Callable[[int, FrameType | None], object] | signal.Handlers
) -> Generator[None]:
    previous = {number: signal.getsignal(number) for number in signals}
    try:
        for number in signals:
            signal.signal(number, handler)
        yield
    finally:
        for number, original in previous.items():
            signal.signal(number, original)


def _git_update_signals() -> contextlib.AbstractContextManager[None]:

    def interrupt(signum: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt(f"Git更新をシグナル{signum}で中断しました")

    return _signal_handlers(_TERMINATION_SIGNALS, interrupt)


@contextlib.contextmanager
def _locked_git_index(index: pathlib.Path, *, wait_seconds: float) -> Generator[None]:
    """標準ロックを保持し、終了状態の代替indexを公開して自身の一時物を回収する。

    競合中は`wait_seconds`まで待ち、所有者が終了した残存ロックは回収する。取得できなければ`LockBusy`を送出する。
    """
    lock = index.with_name(index.name + ".lock")
    # 取得に成功したロックだけをfinallyで扱う。
    identity = stale_lock.acquire(
        lock,
        index=index,
        context=stale_lock.LockContext(git_operation=_any_git_operation, scan_git=_scan_git_processes),
        wait_seconds=wait_seconds,
    )
    alternate: pathlib.Path | None = None
    prepared = False
    try:
        with tempfile.NamedTemporaryFile(prefix="update-dotfiles-index-", dir=index.parent, delete=False) as temporary:
            alternate = pathlib.Path(temporary.name)
        if index.exists():
            shutil.copyfile(index, alternate)
        else:
            alternate.unlink()
        update_dotfiles_runtime.update_index = alternate
        prepared = True
        yield
    finally:
        update_dotfiles_runtime.update_index = None
        # 更新子はすべて回収してからここへ戻る。完了済みGit操作のindexは失敗・中断時も公開する。
        try:
            if alternate is not None:
                current = lock.stat()
                if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                    raise RuntimeError(f"Git更新のロック所有者が変わりました: {lock}")
                if prepared and alternate.exists():
                    os.replace(alternate, index)
        finally:
            try:
                if alternate is not None:
                    try:
                        alternate.unlink(missing_ok=True)
                    finally:
                        alternate.with_name(alternate.name + ".lock").unlink(missing_ok=True)
            finally:
                stale_lock.release(lock, identity)


class _InterruptDeferral:
    """退避から復元までに届いた中断を控え、作業ツリーを戻してから届ける。

    端末のCtrl+Cは子のgitへも届き、gitは無視の設定を自分で外すため、POSIXでは子が継ぐマスクで止める。  pyfltr: allow-comment
    """

    _SIGNALS = (signal.SIGINT, *_TERMINATION_SIGNALS)

    def __init__(self) -> None:
        self._received: list[int] = []
        self._handlers: dict[signal.Signals, Callable[[int, FrameType | None], object] | int | None] = {}
        self._mask: set[int] = set()

    def __enter__(self) -> Self:
        self._handlers = {number: signal.getsignal(number) for number in self._SIGNALS}
        for number in self._SIGNALS:
            signal.signal(number, lambda signum, _frame: self._received.append(signum))
        if sys.platform != "win32":
            self._mask = signal.pthread_sigmask(signal.SIG_BLOCK, self._SIGNALS)
        return self

    def __exit__(self, *_error: object) -> None:
        if sys.platform != "win32":
            signal.pthread_sigmask(signal.SIG_SETMASK, self._mask)
        for number, handler in self._handlers.items():
            signal.signal(number, handler)
        if self._received:
            number = self._received[0]
            self._received.clear()
            signal.raise_signal(number)

    @contextlib.contextmanager
    def allowed(self) -> Generator[None]:
        """この間だけ、中断をすぐに届ける。  pyfltr: allow-comment"""
        try:
            self.__exit__()
            yield
        finally:
            self.__enter__()


def _untracked_tree(stash: str | None) -> str:
    """退避が持つ未追跡ファイルのtreeを返す。未追跡ファイルがなければ空にする。  pyfltr: allow-comment"""
    tree = update_dotfiles_process.git_value("rev-parse", "--verify", "--quiet", f"{stash}^3^{{tree}}") if stash else None
    return tree if tree and update_dotfiles_process.git_value("ls-tree", tree) else ""


def _move_worktree(label: str, branch: str, commit: str, *, saved: str | None) -> tuple[bool, str | None]:
    """競合した作業ツリーを片付け、`branch`を`commit`に置く。成否と、更新の間に加わった編集の退避先を返す。

    ほかの人やエージェントが同時に編集しうるため、内容を捨てる操作（`reset --hard`、`clean`、`rebase --abort`）は使わない。
    今の内容をすべて退避し、その後に加わった編集は、上書きになる移動をGitに拒ませて残す。
    Gitの競合と`saved`の復元だけで生じた内容は作り直せるため、退避を残さない。
    pyfltr: allow-comment
    """
    git_value = update_dotfiles_process.git_value
    run_git_change = update_dotfiles_process.run_git_change
    conflicted = git_value("rev-parse", "--verify", "--quiet", "AUTO_MERGE^{tree}")
    # 未解決のindexのままでは退避できない。  pyfltr: allow-comment
    if not run_git_change("add", "--update", "--", ":/"):
        return False, None
    status = git_value("status", "--porcelain=v1", "--untracked-files=all")
    if status is None:
        return False, None
    edits = None
    if status:
        edits = update_dotfiles_stashing.save_worktree(label)
        if edits is None:
            return False, None
        only_conflict = git_value("rev-parse", f"{edits}^{{tree}}") == conflicted
        if only_conflict and _untracked_tree(edits) in {"", _untracked_tree(saved)}:
            update_dotfiles_stashing.drop_worktree(edits)
            edits = None
    if update_dotfiles_stashing.rebase_in_progress() and not run_git_change("rebase", "--quit"):
        return False, edits
    return run_git_change("checkout", "--quiet", "--no-overwrite-ignore", "--no-track", "-B", branch, commit), edits


def _edits_guidance(edits: str | None) -> str:
    if edits is None:
        return ""
    return (
        f"。更新の間に加わった編集は{edits}に保存しました。"
        f"内容の確認: `git stash show -p --include-untracked {edits}`、復元: `git stash apply {edits}`"
    )


def _restore_after_interrupt(stash_ref: str, *, label: str, branch: str, original_head: str) -> None:
    """取得の中断で更新を終える前に、退避した未コミット内容を作業ツリーへ戻す。  pyfltr: allow-comment"""
    title = update_dotfiles_runtime.current_stage_title
    moved, edits = True, None
    if update_dotfiles_stashing.rebase_in_progress():
        moved, edits = _move_worktree(label, branch, original_head, saved=None)
    if edits is not None:
        update_dotfiles_stashing.record_git_recovery(f"取得の競合を片付けました{_edits_guidance(edits)}")
    if not moved:
        update_dotfiles_stashing.record_saved_worktree(stash_ref, branch=branch)
    elif update_dotfiles_stashing.restore_worktree(stash_ref):
        update_dotfiles_stashing.drop_restored_worktree(stash_ref)
    # 中断した段として、復元の操作でなく取得を案内する。  pyfltr: allow-comment
    update_dotfiles_runtime.current_stage_title = title


def _discard_mise_lock_changes() -> bool:
    status = update_dotfiles_process.git_value("status", "--porcelain=v1", "--", update_dotfiles_runtime.MISE_LOCK)
    if status is None:
        return False
    return not status or update_dotfiles_process.run_git_change("checkout", "HEAD", "--", update_dotfiles_runtime.MISE_LOCK)


def _dirty_tracked_paths(status: str) -> list[str]:
    dirty: list[str] = []
    entries = iter(status.split("\0"))
    for entry in entries:
        if not entry:
            continue
        code = entry[:2]
        path = entry[3:]
        if code[0] in {"R", "C"} or code[1] in {"R", "C"}:
            next(entries, None)
        if code not in {"??", "!!"} and path:
            dirty.append(path)
    return dirty


def _discard_generated_manifest_changes() -> bool:
    status = update_dotfiles_process.git_value(
        "status", "--porcelain=v1", "-z", "--", *update_dotfiles_runtime.GENERATED_MANIFESTS, strip=False
    )
    if status is None:
        return False
    dirty = _dirty_tracked_paths(status)
    if not dirty:
        return True
    tracked_output = update_dotfiles_process.git_value("ls-tree", "-z", "--name-only", "HEAD", "--", *dirty, strip=False)
    if tracked_output is None:
        return False
    tracked = [path for path in tracked_output.split("\0") if path]
    if not tracked:
        return True
    return update_dotfiles_process.run_git_change("checkout", "HEAD", "--", *tracked)


_LOG_GUIDANCE = "update-dotfiles logsで永続ログと原因を確認し、解消しない場合はログを添えてdotfilesの作者へ報告してください。"


def update_git_with_recovery(step_no: int, total: int, *, timeout: int | None, published_head: str | None = None) -> int:
    """最初の変更前に所有を確認し、Git更新区間を標準indexロックで保護する。

    `timeout`はロックを持たないgitの終了待ち、ロックの待機、更新の合計の上限であり、  pyfltr: allow-comment
    待機に使った時間は更新へ渡す上限から差し引く。
    """
    started = time.monotonic()
    value = update_dotfiles_process.git_value("rev-parse", "--git-path", "index")
    if value is None:
        return _skip_git_update("対象indexを解決できない", action=_LOG_GUIDANCE)
    index = pathlib.Path(value)
    if not index.is_absolute():
        index = update_dotfiles_runtime.DOTFILES_ROOT / index
    # 標準ロックが存在する間は、保持者（gitの一時的な操作を含む）の解放を待つ。
    # 待機せずに見送るのは、merge・rebaseなどの操作状態と、gitのプロセスを判定できない場合だけとする。  pyfltr: allow-comment
    wait_deadline = started + stale_lock.lock_wait_seconds(None if timeout is None else float(timeout))
    lock = index.with_name(index.name + ".lock")
    try:
        while True:
            lock_present = lock.exists()
            operation = _git_state_operation() if lock_present else _git_operation_in_progress()
            if operation is True and not lock_present:
                operation = _wait_for_git_processes(wait_deadline)
            if operation:
                return _skip_git_update("既存のGit操作が進行中", operation)
            wait_seconds = max(0.0, wait_deadline - time.monotonic())
            with _git_update_signals(), _locked_git_index(index, wait_seconds=wait_seconds):
                operation = _git_operation_after_lock()
                if not operation:
                    if published_head is not None:
                        return _update_to_published_head(published_head)
                    remaining = None if timeout is None else max(timeout - (time.monotonic() - started), 1.0)
                    return _update_owned_git(step_no, total, timeout=remaining)
            # 確認からロックまでの間に始まったgitは、他のgitを妨げないようロックを放してから待ち直す。  pyfltr: allow-comment
            if isinstance(operation, str) or time.monotonic() >= wait_deadline:
                return _skip_git_update("ロック取得前に開始したGit操作が進行中", operation)
    except stale_lock.LockBusy as busy:
        diagnosis = busy.diagnosis
        guidance = "update-dotfiles logsで永続ログを確認し、所有者が終了していることを確かめてから再実行してください。"
        return _skip_git_update(
            f"対象indexの標準ロックを取得できず、{diagnosis.reason}",
            action=diagnosis.text(guidance),
        )
    except OSError as error:
        update_dotfiles_runtime.logger.exception("Git更新のindex管理に失敗")
        return _skip_git_update(f"対象indexの管理に失敗: {error}", action=_LOG_GUIDANCE)


def _update_to_published_head(published_head: str) -> int:
    git_value = update_dotfiles_process.git_value
    upstream_head = git_value("rev-parse", "--verify", "--quiet", "@{upstream}", local_only=True)
    local_commits = (
        git_value(
            "rev-list", "--no-walk", "--ignore-missing", "--missing=allow-any", upstream_head, published_head, local_only=True
        )
        if upstream_head is not None
        else None
    )
    commit_ids = set(local_commits.splitlines()) if local_commits else set()
    if upstream_head is None or upstream_head not in commit_ids:
        return _skip_git_update(
            "追跡先の取得済みOIDが未解決",
            action="対象checkoutでgit branch -vvを実行して追跡先を確認し、設定済みならgit fetchで追跡refを更新してください。",
        )
    if published_head not in commit_ids:
        return _skip_git_update(
            f"対象checkoutで公開OID（{published_head}）が未解決",
            action="対象checkoutでgit fetchを実行し、追跡refが公開OIDを含むことを確かめてから再実行してください。",
        )
    # 追跡先が公開OIDより先へ進んでいても、fast-forwardは公開OIDまでなので未検証のcommitは入らない。  pyfltr: allow-comment
    if git_value("merge-base", upstream_head, published_head, local_only=True) != published_head:
        return _skip_git_update(
            f"追跡先の取得済みOID（{upstream_head}）が公開OID（{published_head}）を含まない",
            action="対象checkoutでgit fetchを実行し、更新後の追跡refと検収済みの公開OIDを照合してください。"
            "追跡先が分岐していれば次の検収済み公開へ引き継いでください。",
        )
    if not _discard_mise_lock_changes():
        return _skip_git_update("mise.lockの差分を破棄できない", action=_LOG_GUIDANCE)
    if not _discard_generated_manifest_changes():
        return _skip_git_update("派生JSONの差分を破棄できない", action=_LOG_GUIDANCE)
    status = git_value("status", "--porcelain=v1", "--untracked-files=all")
    if status != "":
        return _skip_git_update("作業ツリーのclean状態を確認できない", action=_LOG_GUIDANCE)
    head = git_value("rev-parse", "--verify", "HEAD")
    if head is None:
        return _skip_git_update("HEADを解決できない", action=_LOG_GUIDANCE)
    merge_base = git_value("merge-base", head, published_head, local_only=True)
    if merge_base == published_head and head != published_head:
        # push前の統合を残すためHEADを戻さず、配布物はpost-applyが公開OIDから作る。  pyfltr: allow-comment
        update_dotfiles_runtime.logger.info("HEAD（%s）が公開OID（%s）より先行しているためHEADを保つ", head, published_head)
        return 0
    if merge_base != head:
        return _skip_git_update("公開OIDへfast-forwardできない", action=_LOG_GUIDANCE)
    if head != published_head and not update_dotfiles_process.run_git_change("merge", "--ff-only", published_head):
        return 1
    if git_value("rev-parse", "--verify", "HEAD") != published_head:
        return _skip_git_update("更新後のHEADが公開OIDと異なる", action=_LOG_GUIDANCE)
    return 0


def _update_owned_git(step_no: int, total: int, *, timeout: float | None) -> int:
    """所有区間内で更新し、競合時は復旧参照を保持して上流へ合わせる。"""
    if update_dotfiles_runtime.update_index is None:
        raise RuntimeError("Git更新にはindexの所有が必要です")
    if not update_dotfiles_stashing.sweep_backups():
        print(
            "過去の退避データを確認できませんでしたが、更新を続けます。過去の退避は変更されず残り、今回の退避は別の参照へ保存されます。",
            file=sys.stderr,
        )
        update_dotfiles_runtime.continue_after_failure(
            "過去の退避データの整理",
            "git statusとupdate-dotfiles logsで原因を確かめ、解消しない場合はログを添えて報告してください。",
            update_dotfiles_runtime.last_stderr_tail,
        )
    if not _discard_mise_lock_changes():
        print(
            "mise.lockの差分を破棄できませんでしたが、更新を続けます。破棄できなかった差分は未コミット内容として退避・復元されます。",
            file=sys.stderr,
        )
        update_dotfiles_runtime.continue_after_failure(
            "mise.lockの差分の破棄",
            "git status --short -- mise.lockで状態を確認し、Gitのエラーと書込権限の問題を解消して"
            "update-dotfilesを再実行してください。",
            update_dotfiles_runtime.last_stderr_tail,
        )
    if not _discard_generated_manifest_changes():
        print(
            "派生JSONの差分を破棄できませんでしたが、更新を続けます。破棄できなかった差分は未コミット内容として退避・復元されます。",
            file=sys.stderr,
        )
        update_dotfiles_runtime.continue_after_failure(
            "派生JSONの差分の破棄",
            "git status --short -- agent-toolkit agent-basics .agentsで状態を確認し、Gitのエラーと書込権限の問題を解消して"
            "update-dotfilesを再実行してください。",
            update_dotfiles_runtime.last_stderr_tail,
        )
    branch = update_dotfiles_process.git_value("symbolic-ref", "--quiet", "--short", "HEAD")
    upstream = update_dotfiles_process.git_value("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    original_head = update_dotfiles_process.git_value("rev-parse", "HEAD")
    if not branch or not upstream or not original_head:
        print(
            "現在branch、設定済み上流またはHEADを解決できません。git statusとgit branch -vvで状態を確認し、"
            "branchを選びgit branch --set-upstream-to=<remote>/<branch>で上流を設定して"
            "update-dotfilesを再実行してください。",
            file=sys.stderr,
        )
        return 1
    status = update_dotfiles_process.git_value("status", "--porcelain=v1", "--untracked-files=all")
    if status is None:
        return 1
    remote = update_dotfiles_process.git_value("config", "--get", f"branch.{branch}.remote")
    remote_url = (
        update_dotfiles_process.git_value("config", "--get", f"remote.{remote}.url") if remote and remote != "." else None
    )
    pull = functools.partial(
        update_dotfiles_process.run_git_pull,
        step_no,
        total,
        timeout=timeout,
        remote_url=remote_url,
        original_head=original_head,
    )
    with _InterruptDeferral() as deferral:
        return _pull_over_saved_changes(
            pull,
            deferral,
            dirty=bool(status),
            branch=branch,
            upstream=upstream,
            original_head=original_head,
        )


def _pull_over_saved_changes(
    pull: Callable[[], int],
    deferral: _InterruptDeferral,
    *,
    dirty: bool,
    branch: str,
    upstream: str,
    original_head: str,
) -> int:
    """未コミット内容を退避して取得し、作業ツリーへ戻す。中断は取得の間だけ受け付ける。  pyfltr: allow-comment"""
    suffix = f"{time.time_ns()}-{os.getpid()}"
    edits_label = f"update-dotfiles-{suffix}-edits"
    stash_ref = update_dotfiles_stashing.save_worktree(f"update-dotfiles-{suffix}") if dirty else None
    if stash_ref is not None:
        print("未コミット変更を一時保存しました。更新後に復元します。")
    elif dirty:
        return 1

    try:
        with deferral.allowed():
            pull_code = pull()
    except KeyboardInterrupt:
        if stash_ref is not None:
            _restore_after_interrupt(stash_ref, label=edits_label, branch=branch, original_head=original_head)
        raise
    except update_dotfiles_process.GitReclaimError:
        # 残ったgitが作業ツリーを書き換えうるため復元せず、所在だけを伝える。  pyfltr: allow-comment
        if stash_ref is not None:
            update_dotfiles_stashing.record_saved_worktree(stash_ref, branch=branch)
        raise
    rebase_in_progress = update_dotfiles_stashing.rebase_in_progress()
    if pull_code != 0 and not rebase_in_progress:
        if stash_ref is not None and update_dotfiles_stashing.restore_worktree(stash_ref):
            update_dotfiles_stashing.drop_restored_worktree(stash_ref)
        return pull_code
    if pull_code == 0:
        if stash_ref is None:
            return 0
        edited = update_dotfiles_process.git_value("status", "--porcelain=v1", "--untracked-files=all") != ""
        if update_dotfiles_stashing.restore_worktree(stash_ref):
            return 0 if update_dotfiles_stashing.drop_restored_worktree(stash_ref) else 1
        if edited:
            update_dotfiles_stashing.record_git_recovery(
                "取得の間に加わった編集があるため、作業ツリーをそのまま残しました。"
                f"更新前の未コミット変更は{stash_ref}にあります。git statusで編集と競合を確かめ、"
                f"`git stash show -p --include-untracked {stash_ref}`の内容を取り込んでから"
                "update-dotfilesを再実行してください。"
            )
            return 1

    recovery_branch = f"update-dotfiles-recovery-{suffix}"
    if not update_dotfiles_process.run_git_change("branch", recovery_branch, original_head):
        update_dotfiles_stashing.record_git_recovery(
            "復旧用branchを保存できなかったため、自動回復を中止します。"
            f"git branch {recovery_branch} {original_head}で元HEADを保存し、git statusで競合を確認してください。"
            "解消できない場合は、このログをdotfilesの作者へ報告してください。"
            + (
                f"未コミット変更は{stash_ref}にあります。更新前に戻す場合は、次を順に実行してください: "
                f"`git branch {recovery_branch} {original_head}`、"
                + update_dotfiles_stashing.apply_steps(stash_ref, branch=recovery_branch)
                if stash_ref
                else ""
            ),
        )
        return 1
    moved, edits = _move_worktree(edits_label, branch, upstream, saved=stash_ref)
    return_to_original = (
        f"。更新前に戻す場合: `git switch {recovery_branch}`"
        + (f"。未コミット変更の復元: `git stash apply --index {stash_ref}`" if stash_ref else "")
        + _edits_guidance(edits)
    )
    if not moved:
        steps = update_dotfiles_stashing.clearing_steps()
        stopped = update_dotfiles_stashing.stopped_save(edits_label) if edits is None else None
        update_dotfiles_stashing.record_git_recovery(
            "競合からの回復を中止しました。"
            + (
                f"作業ツリーの今の内容の一部は{stopped}にだけあります。先に、{stopped}からの復元として示した操作を実行してください。"
                if stopped
                else "作業ツリーの今の内容は変えずに残しています。"
            )
            + (f"先に次を順に実行してください: {'、'.join(steps)}。" if steps else "")
            + f"上流へ合わせる場合: `git checkout --no-overwrite-ignore --no-track -B {branch} {upstream}`"
            f"（上書きを拒まれたファイルは、別の場所へ移してから再実行する）{return_to_original}"
        )
        return 1
    update_dotfiles_stashing.record_git_recovery(f"競合から回復し、{branch}を{upstream}へ更新しました{return_to_original}")
    if edits is not None:
        update_dotfiles_runtime.continue_after_failure(
            "更新の間に加わった編集の復元",
            f"git stash show -p --include-untracked {edits}で内容を確かめ、git stash apply {edits}で戻してください。",
            f"競合の回復のため、更新の間に加わった編集を{edits}へ移した",
        )
    return 0
