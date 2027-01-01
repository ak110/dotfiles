import contextlib
import dataclasses
import os
import pathlib
import shlex
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from types import FrameType

import update_dotfiles_apply
import update_dotfiles_pager_wait
import update_dotfiles_process
import update_dotfiles_runtime
import update_dotfiles_stashing
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._git import stale_lock

from pytools._internal import log_format, sync_report

_COMMAND_CHARACTERS = 200


@dataclasses.dataclass
class _GitWait:
    seconds: float = 0.0
    commands: dict[int, str] = dataclasses.field(default_factory=dict)

    @contextlib.contextmanager
    def measure(self) -> Generator[None]:
        started = time.monotonic()
        try:
            yield
        finally:
            self.seconds += time.monotonic() - started

    def observe(self, scan: stale_lock.ProcessScan) -> stale_lock.ProcessScan:
        for process in scan.processes:
            command = " ".join(redact_secrets(shlex.join(process.argv)).split()) or process.name
            if len(command) > _COMMAND_CHARACTERS:
                command = command[:_COMMAND_CHARACTERS] + "…"
            self.commands.setdefault(process.pid, f"{command}（PID {process.pid}）")
        return scan

    def log(self, total: float) -> None:
        logger = update_dotfiles_runtime.logger
        # ロックの解放を待つと、少なくとも1回の確認の間隔だけかかる。それより短い取得は待ちではない。
        # pyfltr: allow-comment(判断の理由)
        if self.commands or self.seconds >= stale_lock.POLL_INITIAL_SECONDS:
            others = "、".join(self.commands.values()) or "確認できなかった"
            logger.info("    内訳: 実行中のgitの終了待ちの合計（%.1f秒）、相手: %s", self.seconds, others)
        logger.info("    内訳: 待ちを除くGit更新（%.1f秒）", max(0.0, total - self.seconds))


_git_wait = _GitWait()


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


def _scan_blocking_git_processes() -> stale_lock.ProcessScan:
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
    state = _git_state_operation()
    if state:
        return state
    scan = _scan_git_processes()
    return bool(scan.processes) or scan.indeterminate


def _git_operation_in_progress() -> str | bool:
    state = _git_state_operation()
    if state:
        return state
    scan = _git_wait.observe(_scan_blocking_git_processes())
    return bool(scan.processes) or scan.indeterminate


_PROCESS_EXIT_GRACE_SECONDS = 2.0
"""gitはロックを解放してからプロセスが終了するため、取得直後の走査にはまだ生存中として現れうる。
pyfltr: allow-comment(外部制約)
"""


def _git_operation_after_lock() -> str | bool:
    deadline = time.monotonic() + _PROCESS_EXIT_GRACE_SECONDS
    operation = _git_operation_in_progress()
    if operation is not True:
        return operation
    with _git_wait.measure():
        while operation is True and time.monotonic() < deadline:
            time.sleep(0.05)
            operation = _git_operation_in_progress()
    return operation


_PROCESS_POLL_SECONDS = 0.25


def _wait_for_git_processes(deadline: float) -> str | bool:
    announced = False
    while True:
        state = _git_state_operation()
        if state:
            return state
        scan = _git_wait.observe(_scan_blocking_git_processes())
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
    lock = index.with_name(index.name + ".lock")
    with _git_wait.measure():
        identity = stale_lock.acquire(
            lock,
            index=index,
            context=stale_lock.LockContext(
                git_operation=_any_git_operation, scan_git=lambda: _git_wait.observe(_scan_git_processes())
            ),
            wait_seconds=wait_seconds,
        )
    alternate: pathlib.Path | None = None
    prepared = False

    def replace_index(source: pathlib.Path) -> None:
        current = lock.stat()
        if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
            raise RuntimeError(f"Git更新のロック所有者が変わりました: {lock}")
        os.replace(source, index)

    try:
        with tempfile.NamedTemporaryFile(prefix="update-dotfiles-index-", dir=index.parent, delete=False) as temporary:
            alternate = pathlib.Path(temporary.name)
        if index.exists():
            shutil.copyfile(index, alternate)
        else:
            alternate.unlink()
        update_dotfiles_runtime.update_index = alternate
        update_dotfiles_runtime.publish_index = replace_index
        prepared = True
        yield
    finally:
        update_dotfiles_runtime.update_index = None
        update_dotfiles_runtime.publish_index = None
        try:
            if prepared and alternate is not None and alternate.exists():
                replace_index(alternate)
        finally:
            try:
                if alternate is not None:
                    try:
                        alternate.unlink(missing_ok=True)
                    finally:
                        alternate.with_name(alternate.name + ".lock").unlink(missing_ok=True)
            finally:
                stale_lock.release(lock, identity)


def _timed(name: str) -> contextlib.AbstractContextManager[None]:
    return log_format.timed(update_dotfiles_runtime.logger, name)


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
    global _git_wait  # noqa: PLW0603
    _git_wait = _GitWait()
    started = time.monotonic()
    try:
        return _update_git(step_no, total, started=started, timeout=timeout, published_head=published_head)
    finally:
        _git_wait.log(time.monotonic() - started)


def _update_git(step_no: int, total: int, *, started: float, timeout: int | None, published_head: str | None) -> int:
    value = update_dotfiles_process.git_value("rev-parse", "--git-path", "index")
    if value is None:
        return _skip_git_update("対象インデックスを解決できない", action=_LOG_GUIDANCE)
    index = pathlib.Path(value)
    if not index.is_absolute():
        index = update_dotfiles_runtime.DOTFILES_ROOT / index
    wait_deadline = started + stale_lock.lock_wait_seconds(None if timeout is None else float(timeout))
    lock = index.with_name(index.name + ".lock")
    try:
        while True:
            lock_present = lock.exists()
            operation = _git_state_operation() if lock_present else _git_operation_in_progress()
            if operation is True and not lock_present:
                with _git_wait.measure():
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
            if isinstance(operation, str) or time.monotonic() >= wait_deadline:
                return _skip_git_update("ロック取得前に開始したGit操作が進行中", operation)
    except stale_lock.LockBusy as busy:
        diagnosis = busy.diagnosis
        guidance = "update-dotfiles logsで永続ログを確認し、所有者が終了していることを確かめてから再実行してください。"
        return _skip_git_update(
            f"対象インデックスの標準ロックを取得できず、{diagnosis.reason}",
            action=diagnosis.text(guidance),
        )
    except OSError as error:
        update_dotfiles_runtime.logger.exception("Git更新のインデックス管理に失敗")
        return _skip_git_update(f"対象インデックスの管理に失敗: {error}", action=_LOG_GUIDANCE)


_CHEZMOI_SOURCE = ".chezmoi-source/"
"""`chezmoi apply`は未追跡のファイルも配る。プラグインはコミットから組み立てるため、ほかの未追跡のファイルは配布物に入らない。
pyfltr: allow-comment(外部制約)
"""
_NAMED_FILES = 10


def _name_files(paths: list[str]) -> str:
    names = "、".join(paths[:_NAMED_FILES])
    return names if len(paths) <= _NAMED_FILES else f"{names}、ほか{len(paths) - _NAMED_FILES}件"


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
            action="対象チェックアウトでgit branch -vvを実行して追跡先を確認し、"
            "設定済みならgit fetchで追跡refを更新してください。",
        )
    if published_head not in commit_ids:
        return _skip_git_update(
            f"対象チェックアウトで公開OID（{published_head}）が未解決",
            action="対象チェックアウトでgit fetchを実行し、追跡refが公開OIDを含むことを確かめてから再実行してください。",
        )
    if git_value("merge-base", upstream_head, published_head, local_only=True) != published_head:
        return _skip_git_update(
            f"追跡先の取得済みOID（{upstream_head}）が公開OID（{published_head}）を含まない",
            action="対象チェックアウトでgit fetchを実行し、更新後の追跡refと検収済みの公開OIDを照合してください。"
            "追跡先が分岐していれば次の検収済み公開へ引き継いでください。",
        )
    if not _discard_mise_lock_changes():
        return _skip_git_update("mise.lockの差分を破棄できない", action=_LOG_GUIDANCE)
    if not _discard_generated_manifest_changes():
        return _skip_git_update("派生JSONの差分を破棄できない", action=_LOG_GUIDANCE)
    status = git_value("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", strip=False)
    if status is None:
        return _skip_git_update("作業ツリーのclean状態を確認できない", action=_LOG_GUIDANCE)
    entries = [(entry[:2], entry[3:]) for entry in status.split("\0") if entry]
    blocking = [path for code, path in entries if code != "??" or path.startswith(_CHEZMOI_SOURCE)]
    if blocking:
        return _skip_git_update(
            f"未検収の変更が配布物に入りうる（{_name_files(blocking)}）",
            action="要る変更はコミットするか作業ツリーの外へ移し、要らないものは消してから、update-dotfilesを再実行してください。",
        )
    if entries:
        update_dotfiles_runtime.logger.info(
            "配布に使わない未追跡のファイルを残したまま更新します: %s", _name_files([path for _code, path in entries])
        )
    head = git_value("rev-parse", "--verify", "HEAD")
    if head is None:
        return _skip_git_update("HEADを解決できない", action=_LOG_GUIDANCE)
    merge_base = git_value("merge-base", head, published_head, local_only=True)
    if merge_base == published_head and head != published_head:
        update_dotfiles_runtime.logger.info("HEAD（%s）が公開OID（%s）より先行しているためHEADを保つ", head, published_head)
        return 0
    if merge_base != head:
        return _skip_git_update("公開OIDへfast-forwardできない", action=_LOG_GUIDANCE)
    if head != published_head and not (
        update_dotfiles_apply.keeps_ignored_files(head, published_head)
        and update_dotfiles_process.run_git_change("merge", "--ff-only", published_head)
    ):
        return 1
    if git_value("rev-parse", "--verify", "HEAD") != published_head:
        return _skip_git_update("更新後のHEADが公開OIDと異なる", action=_LOG_GUIDANCE)
    return 0


def _update_owned_git(step_no: int, total: int, *, timeout: float | None) -> int:
    if update_dotfiles_runtime.update_index is None:
        raise RuntimeError("Git更新にはインデックスの所有が必要です")
    with _timed("過去の写しの整理"):
        swept = update_dotfiles_stashing.sweep_backups()
    if not swept:
        print(
            "過去の写しを確認できませんでしたが、更新を続けます。過去の写しは変更されず残ります。",
            file=sys.stderr,
        )
        update_dotfiles_runtime.continue_after_failure(
            "過去の写しの整理",
            "git statusとupdate-dotfiles logsで原因を確かめ、解消しない場合はログを添えて報告してください。",
            update_dotfiles_runtime.last_stderr_tail,
        )
    with _timed("mise.lockの差分の破棄"):
        discarded = _discard_mise_lock_changes()
    if not discarded:
        print(
            "mise.lockの差分を破棄できませんでしたが、更新を続けます。破棄できなかった差分は未コミット変更として扱います。",
            file=sys.stderr,
        )
        update_dotfiles_runtime.continue_after_failure(
            "mise.lockの差分の破棄",
            "git status --short -- mise.lockで状態を確認し、Gitのエラーと書込権限の問題を解消して"
            "update-dotfilesを再実行してください。",
            update_dotfiles_runtime.last_stderr_tail,
        )
    with _timed("派生JSONの差分の破棄"):
        discarded = _discard_generated_manifest_changes()
    if not discarded:
        print(
            "派生JSONの差分を破棄できませんでしたが、更新を続けます。破棄できなかった差分は未コミット変更として扱います。",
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
    if not branch or not upstream or not update_dotfiles_process.git_value("rev-parse", "HEAD"):
        print(
            "現在ブランチ、設定済み上流またはHEADを解決できません。git statusとgit branch -vvで状態を確認し、"
            "ブランチを選びgit branch --set-upstream-to=<remote>/<branch>で上流を設定して"
            "update-dotfilesを再実行してください。",
            file=sys.stderr,
        )
        return 1
    remote = update_dotfiles_process.git_value("config", "--get", f"branch.{branch}.remote")
    remote_url = (
        update_dotfiles_process.git_value("config", "--get", f"remote.{remote}.url") if remote and remote != "." else None
    )
    with _timed("上流の取得"):
        code = update_dotfiles_process.run_git_pull(step_no, total, timeout=timeout, remote_url=remote_url)
    if code:
        return code
    with _timed("作業ツリーへの反映"):
        return update_dotfiles_apply.apply_upstream(branch, upstream)
