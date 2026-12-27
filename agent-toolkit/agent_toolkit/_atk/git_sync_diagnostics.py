from __future__ import annotations

import pathlib
import shlex
import subprocess
import sys
from typing import Protocol

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common import network_failures
from agent_toolkit._common.next_action import recover_from_failure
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


def unsaved_overlap(private_notes: pathlib.Path, target: str, *, result_runner: GitResultRunner) -> list[str]:
    """Gitの診断の文は表示の言語で変わるため、文では判定しない。 pyfltr: allow-comment(外部制約)"""
    incoming = result_runner(["diff", "--name-only", "--no-renames", "-z", "HEAD", target, "--"], private_notes)
    unsaved = result_runner(
        ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignored"], private_notes
    )
    if incoming.returncode != 0 or unsaved.returncode != 0:
        return []
    changed = {pathlib.PurePath(name) for name in incoming.stdout.split("\0") if name}
    parents = {parent for path in changed for parent in path.parents}
    local = (pathlib.PurePath(row[3:]) for row in unsaved.stdout.split("\0") if row)
    return [path.as_posix() for path in local if path in changed or path in parents or changed.intersection(path.parents)]


def unsaved_changes_details(
    private_notes: pathlib.Path,
    paths: list[str],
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
    reason_lines = [
        f"{UNSAVED_CHANGES_REASON}: {private_notes}（未取り込みと未プッシュのコミット: {count_text}）",
    ]
    reason_lines += (f"- {name}" for name in paths)
    return "\n".join(reason_lines)


def _recovery_command(private_notes: pathlib.Path, *args: str) -> str:
    if sys.platform == "win32":
        path = str(private_notes).replace("'", "''")
        command = " ".join(f"'{arg}'" if any(char in arg for char in "@<>") else arg for arg in args)
        return f"`git -C '{path}' {command}`"
    return f"`{shlex.join(['git', '-C', str(private_notes), *args])}`"


def unsaved_changes_next_action(private_notes: pathlib.Path, *, retry: bool = True) -> str:
    return (
        f"{_recovery_command(private_notes, 'status')}で未保存の変更を確認してください。"
        "重なったファイルがGitの無視対象なら、private-notesの外へ移してください。"
        "残す変更をまとめて保存・同期するには`atk wi commit`を実行してください。"
        + ("その後、元の操作を再実行してください。" if retry else "")
    )


def report_unsaved_changes(private_notes: pathlib.Path, paths: list[str], *, result_runner: GitResultRunner) -> None:
    _outcome.report_failure(
        unsaved_changes_details(private_notes, paths, result_runner=result_runner),
        next_action=unsaved_changes_next_action(private_notes),
        check=Check.DATA,
    )


def rebase_next_action(private_notes: pathlib.Path) -> str:
    abort = _recovery_command(private_notes, "-c", "submodule.recurse=false", "rebase", "--abort")
    return (
        f"{_recovery_command(private_notes, 'status')}で途中のリベースを確かめ、直しかけの内容があれば"
        f"{private_notes}の外へ控える。{abort}で中止してから、元の`atk`操作を再実行してください。"
        "重なった変更は、同期がWIごとに合成します。"
    )


def _sync_failure_next_action(resolved: pathlib.Path, error: subprocess.CalledProcessError) -> tuple[str, str]:
    outputs = [output for output in (error.output, error.stderr) if isinstance(output, str)]
    text = "\n".join(outputs)
    retry = "解消後、失敗した`atk`操作を再実行すると同期を完了できる"
    if any(marker.lower() in text.lower() for marker in network_failures.AUTH_FAILURE_MARKERS):
        return (
            "リモートの認証に失敗した",
            f"`git -C {resolved} remote -v`で接続先を確認し、認証情報（SSH鍵または資格情報）を設定する。{retry}。"
            "認証情報を設定できない場合はユーザーへ報告する",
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
        f"確認: `git -C {resolved} status`\n{retry}",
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
