from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import pathlib
import shlex
import subprocess
import sys
from collections.abc import Generator
from typing import Protocol

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common import network_failures
from agent_toolkit._common.next_action import ActionableError, recover_from_failure
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command

_REPORTED_ATTRIBUTE = "_atk_sync_failure_reported"

GIT_TIMEOUT_NEXT_ACTION = "リモートへの接続（ネットワーク、VPN、認証）を確かめてから、失敗した操作を再実行する"


class GitResultRunner(Protocol):
    def __call__(self, args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess[str]: ...


class RebaseInProgressError(RuntimeError):
    def __init__(self, reason: str, private_notes: pathlib.Path) -> None:
        super().__init__(reason)
        self.next_action = rebase_next_action(private_notes)


class SharingUndecidedError(ActionableError):
    pass


class ClaimRefusedError(subprocess.CalledProcessError):
    """再試行する呼び出し側があるため、送出する側は報告せず、最後に受けた側が報告する。
    pyfltr: allow-comment(判断の理由)
    """

    reason = "プッシュをリモートが拒否したため、今回の状態の変更を取り消した"
    next_action = "同じ操作を再実行する。別の担当が先に着手していれば、その項目は選び直す"

    def __str__(self) -> str:
        return self.reason


def git_timeout_reason(error: subprocess.TimeoutExpired) -> str:
    command = " ".join(error.cmd) if isinstance(error.cmd, list | tuple) else str(error.cmd)
    return (
        f"gitが時間上限の{error.timeout:.0f}秒に達したため、子プロセスまで止めて打ち切った: `{command}`"
        f"（作業ディレクトリ: {_git_command.timeout_cwd(error)}）"
    )


def mark_reported(error: subprocess.SubprocessError) -> None:
    setattr(error, _REPORTED_ATTRIBUTE, True)


def is_reported(error: subprocess.SubprocessError) -> bool:
    return bool(getattr(error, _REPORTED_ATTRIBUTE, False))


UNSAVED_CHANGES_REASON = "共有先で変わったファイルに未保存の変更があるため、取り込めない"


@dataclasses.dataclass(frozen=True)
class Overlap:
    paths: list[str]
    ignored: list[str]

    def reason(self, notes: pathlib.Path) -> str:
        lines = [f"{UNSAVED_CHANGES_REASON}: {notes}"]
        lines.extend(f"- {name}" for name in self.paths)
        lines.extend(f"- {name}（Gitの無視対象）" for name in self.ignored)
        return "\n".join(lines)

    def next_action(self, notes: pathlib.Path, *, retry: bool = False, push: bool = False) -> str:
        move = "無視対象のファイルをprivate-notesの外へ移してください。" if self.ignored else ""
        if self.paths:
            return move + unsaved_changes_next_action(notes, retry=retry)
        if push:
            return move + "その後、未コミットの変更もまとめて送るには`atk wi commit`を実行してください。"
        return move + ("その後、元の操作を再実行してください。" if retry else "`atk wi pull`で取り込んでください。")


class UnsavedChangesError(subprocess.CalledProcessError):
    def __init__(self, error: subprocess.CalledProcessError, overlap: Overlap) -> None:
        super().__init__(error.returncode, error.cmd, error.output, error.stderr)
        self.overlap = overlap


def unsaved_overlap(private_notes: pathlib.Path, target: str, *, result_runner: GitResultRunner) -> Overlap | None:
    """Gitの診断の文は表示の言語で変わるため、文では判定しない。 pyfltr: allow-comment(外部制約)"""
    incoming = result_runner(["diff", "--name-only", "--no-renames", "-z", "HEAD", target, "--"], private_notes)
    unsaved = result_runner(
        ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignored"], private_notes
    )
    if incoming.returncode != 0 or unsaved.returncode != 0:
        return None
    changed = {pathlib.PurePath(name) for name in incoming.stdout.split("\0") if name}
    parents = {parent for path in changed for parent in path.parents}
    overlap = Overlap([], [])
    for row in unsaved.stdout.split("\0"):
        if not row:
            continue
        path = pathlib.PurePath(row[3:])
        if path in changed or path in parents or changed.intersection(path.parents):
            (overlap.ignored if row.startswith("!!") else overlap.paths).append(row[3:])
    return overlap if overlap.paths or overlap.ignored else None


def _commit_counts(
    private_notes: pathlib.Path,
    *,
    result_runner: GitResultRunner,
) -> str:
    count_text = "取得できなかった"
    try:
        counts = result_runner(["rev-list", "--left-right", "--count", "HEAD...@{u}"], private_notes)
        if counts.returncode == 0:
            fields = counts.stdout.split()
            if len(fields) == 2:
                count_text = f"ローカルのみ{fields[0]}件、upstreamのみ{fields[1]}件"
    except OSError, subprocess.SubprocessError:
        pass
    return f"未取り込みと未プッシュのコミット: {count_text}"


def _recovery_command(private_notes: pathlib.Path, *args: str) -> str:
    if sys.platform == "win32":
        path = str(private_notes).replace("'", "''")
        command = " ".join(f"'{arg}'" if any(char in arg for char in "@<>") else arg for arg in args)
        return f"`git -C '{path}' {command}`"
    return f"`{shlex.join(['git', '-C', str(private_notes), *args])}`"


def unsaved_changes_next_action(private_notes: pathlib.Path, *, retry: bool = True) -> str:
    return (
        f"{_recovery_command(private_notes, 'status')}で未保存の変更を確認してください。"
        "残す変更をまとめて保存・同期するには`atk wi commit`を実行してください。"
        + ("その後、元の操作を再実行してください。" if retry else "")
    )


_DEFERRED: contextvars.ContextVar[dict[pathlib.Path, tuple[str, str]] | None] = contextvars.ContextVar(
    "deferred-push-warnings", default=None
)


_NOTICED: contextvars.ContextVar[set[pathlib.Path] | None] = contextvars.ContextVar("missing-upstream-notices", default=None)


def first_notice(private_notes: pathlib.Path) -> bool:
    noticed = _NOTICED.get()
    if noticed is None:
        return True
    if private_notes in noticed:
        return False
    noticed.add(private_notes)
    return True


@contextlib.contextmanager
def combine_sync_warnings() -> Generator[None]:
    """送信の保留と続く受信の失敗が重なったら、最後の診断でまとめて案内する。 pyfltr: allow-comment(判断の理由)"""
    pending: dict[pathlib.Path, tuple[str, str]] = {}
    with _DEFERRED.set(pending), _NOTICED.set(set()):
        try:
            yield
        finally:
            for message, action in pending.values():
                _outcome.report_warning(message, next_action=action)


def report_unsaved_changes(
    private_notes: pathlib.Path, overlap: Overlap, *, result_runner: GitResultRunner, deferred: bool = False
) -> None:
    pending = _DEFERRED.get()
    held = deferred or (pending is not None and pending.pop(private_notes, None) is not None)
    reason = overlap.reason(private_notes)
    if held:
        reason = f"手元のコミットのプッシュを保留した。{reason}"
    message = f"{reason}\n{_commit_counts(private_notes, result_runner=result_runner)}"
    action = overlap.next_action(private_notes, retry=not held, push=held)
    if not deferred:
        _outcome.report_failure(message, next_action=action, check=Check.DATA)
    elif pending is None:
        _outcome.report_warning(message, next_action=action)
    else:
        pending[private_notes] = message, action


_RETRY = "元の`atk`操作を再実行"


def after_save(next_action: str) -> str:
    """保存を終えた操作をやり直すと、同じ内容が2件になる。 pyfltr: allow-comment(判断の理由)"""
    return next_action.replace(_RETRY, "`atk wi commit`を実行")


def rebase_next_action(private_notes: pathlib.Path) -> str:
    status = _recovery_command(private_notes, "status")
    if _joins_unrelated_histories(private_notes):
        return (
            f"{status}に出た競合を、残す内容へ直して{_recovery_command(private_notes, 'add', '<file>')}し、"
            f"{_recovery_command(private_notes, '-c', 'core.editor=true', 'rebase', '--continue')}で進める。"
            f"リベースが終わるまで繰り返してから、{_RETRY}してください。"
        )
    abort = _recovery_command(private_notes, "-c", "submodule.recurse=false", "rebase", "--abort")
    return (
        f"{status}で途中のリベースを確かめ、直しかけの内容があれば"
        f"{private_notes}の外へ控える。{abort}で中止してから、{_RETRY}してください。"
        "重なった変更は、同期がWIごとに合成します。"
    )


def _joins_unrelated_histories(private_notes: pathlib.Path) -> bool:
    """この時に中止を案内すると、共通の履歴が無い状態へ戻り、同じリベースを案内し続ける。 pyfltr: allow-comment(判断の理由)"""
    try:
        directory = private_notes / _git_command.output(["rev-parse", "--git-path", "rebase-merge"], private_notes)
        ends = [(directory / name).read_text(encoding="utf-8").strip() for name in ("onto", "orig-head")]
        return _git_command.query(["merge-base", *ends], private_notes, absent=(1,)) is None
    except OSError, subprocess.SubprocessError:
        return False


def detached_next_action(private_notes: pathlib.Path, branch: str) -> str:
    return (
        f"{_recovery_command(private_notes, 'log', '--oneline', f'{branch}..HEAD')}で、離れている間のコミットを控える。"
        f"{_recovery_command(private_notes, 'switch', branch)}でブランチへ戻し、控えたコミットのうち要るものを"
        f"`cherry-pick`で入れてから、{_RETRY}してください。"
    )


def untracked_next_action(private_notes: pathlib.Path, remote: str, branch: str) -> str:
    def command(*args: str) -> str:
        return _recovery_command(private_notes, *args)

    return "\n".join(
        (
            f"{command('fetch', remote)}の後、{command('branch', '-r')}に出た共有先のブランチに合わせて進める",
            f"- 何も出ない（まだ誰も送信していない）: {command('push', '-u', remote, branch)}",
            f"- {remote}/{branch}が出た: {_RETRY}する",
            f"- 別の名前だけが出た（改名された）: {command('branch', '-m', '<branch>')}で手元も同じ名前にし、"
            f"{command('branch', f'--set-upstream-to={remote}/<branch>')}",
            f"- 共有せず手元だけで使う: {command('branch', '--unset-upstream')}",
        )
    )


def unrelated_histories(private_notes: pathlib.Path) -> SharingUndecidedError:
    return SharingUndecidedError(
        f"private-notesの手元と共有先に、共通の履歴が無い（別の場所が先に最初の送信をした）: {private_notes}",
        next_action=(
            f"{_recovery_command(private_notes, 'rebase', '--root', '--onto', '@{u}')}で、手元のコミットを共有先の履歴の上へ"
            f"移してから、{_RETRY}してください。"
        ),
    )


def local_upstream_next_action(private_notes: pathlib.Path) -> str:
    return (
        f"{_recovery_command(private_notes, 'branch', '--set-upstream-to=<remote>/<branch>')}で、リモートのブランチを"
        f"追跡先に設定してから、{_RETRY}してください。"
    )


def missing_upstream_next_action(private_notes: pathlib.Path) -> str:
    return (
        f"`git -C {private_notes} branch --set-upstream-to=<remote>/<branch>`でupstreamを設定するか、"
        f"`git -C {private_notes} push -u <remote> <branch>`でブランチを送信してから同期する"
    )


def unreadable_next_action(private_notes: pathlib.Path) -> str:
    return f"{_recovery_command(private_notes, 'status')}で失敗の原因を確かめて直してから、{_RETRY}してください。"


_RETRY_AFTER_FIX = "解消後、失敗した`atk`操作を再実行すると同期を完了できる"


def auth_first_step(notes: pathlib.Path) -> str:
    return f"`git -C {notes} remote -v`で接続先を確認し、認証情報（SSH鍵または資格情報）を設定する。"


def _sync_failure_next_action(resolved: pathlib.Path, error: subprocess.CalledProcessError) -> tuple[str, str]:
    outputs = [output for output in (error.output, error.stderr) if isinstance(output, str)]
    text = "\n".join(outputs)
    if network_failures.is_auth_failure(text):
        return (
            "リモートの認証に失敗した",
            f"{auth_first_step(resolved)}{_RETRY_AFTER_FIX}。認証情報を設定できない場合はユーザーへ報告する",
        )
    if network_failures.is_transient_process_failure(error.returncode, text):
        return (
            "リモートへ接続できなかった",
            recover_from_failure(
                component="Gitの接続",
                evidence="リモートの診断と設定",
                first_step=f"ネットワーク接続と `git -C {resolved} remote -v` の接続先を確認し、誤設定なら認可内で直す",
                retry="接続を回復し、先行操作の未適用を確認した場合だけ再実行する",
            ),
        )
    if any(marker.lower() in text.lower() for marker in network_failures.NON_FAST_FORWARD_MARKERS):
        return (
            "upstreamにローカルへ無いコミットがある",
            f"`git -C {resolved} status`と`git -C {resolved} log --left-right --oneline HEAD...@{{u}}`で差分を確認し、"
            f"`atk wi commit`でロック下の取込と送信を行ってから失敗した`atk`操作を再実行する",
        )
    return (
        "直前のgitの出力が失敗理由である。認証、ネットワーク接続、リモートの状態のいずれかを解消する",
        f"確認: `git -C {resolved} status`\n{_RETRY_AFTER_FIX}",
    )


def report_sync_failure(
    private_notes: pathlib.Path,
    operation: str,
    error: subprocess.CalledProcessError,
) -> None:
    resolved = private_notes.resolve()
    cause, next_action = _sync_failure_next_action(resolved, error)
    _outcome.report_failure(f"private-notesの{operation}に失敗した: {resolved}。{cause}", next_action=next_action)


def report_sync_timeout(private_notes: pathlib.Path, operation: str, error: subprocess.TimeoutExpired) -> None:
    if is_reported(error):
        return
    _outcome.report_failure(
        f"private-notesの{operation}に失敗した: {private_notes.resolve()}。{git_timeout_reason(error)}",
        next_action=GIT_TIMEOUT_NEXT_ACTION,
    )
    mark_reported(error)
