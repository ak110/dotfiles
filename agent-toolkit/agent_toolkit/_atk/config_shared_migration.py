from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Callable

import filelock

from agent_toolkit._atk import config_settings as _settings
from agent_toolkit._atk import outcome
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_repository_readers, git_sync
lazy from agent_toolkit._atk.wi import background_sync
lazy from agent_toolkit._atk.wi import sync as wi_sync
lazy from agent_toolkit._git import command as git_command

_REPOSITORIES = "repositories"


def shared_write_path() -> pathlib.Path | None:
    """共有設定の保存先を返す。  pyfltr: allow-comment

    private-notesにremoteがないときも同じファイルへ書き、同期はremoteができてから行う。
    private-notesがないかGitの作業ツリーでないときは`None`を返し、呼び出し元は端末側へ書く。
    """
    return _settings.shared_storage_path()


def commit_values(path: pathlib.Path, values: dict[str, str], message: str, *, notes_root: pathlib.Path | None = None) -> None:
    notes = notes_root or path.parent
    tracked = path.relative_to(notes).as_posix()
    existed = path.exists()
    atomic_write(path, json.dumps(values, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    try:
        wi_sync.commit_and_push(notes, message, [tracked], skip_push=True)
    except OSError, subprocess.SubprocessError:
        git_command.run(["reset", "--", tracked], cwd=notes, check=True)
        if existed:
            git_command.run(["restore", "--worktree", "--", tracked], cwd=notes, check=True)
        else:
            path.unlink()
        raise


def _sync(notes: pathlib.Path, path: pathlib.Path, *, allow_offline: bool = False) -> bool:
    del path
    wi_sync.ensure_mutation_allowed(notes)
    if allow_offline:
        try:
            wi_sync.run_git(["fetch"], notes)
        except subprocess.SubprocessError:
            return False
    # 共有先へ届かない間に残したcommitがあれば、共有先の上へ載せ直して共有設定をキー単位で合成する。  pyfltr: allow-comment
    git_sync.pull(notes, run_git=wi_sync.run_git)
    return True


def _push_pending(notes: pathlib.Path, *, allow_offline: bool) -> bool:
    try:
        wi_sync.push_pending_commits(notes)
    except subprocess.SubprocessError:
        if not allow_offline or git_sync.is_rebase_in_progress(notes):
            raise
        return False
    return True


def _verify_committed(notes: pathlib.Path, tracked: str, expected: dict[str, str]) -> None:
    result = git_command.run(["show", f"HEAD:{tracked}"], cwd=notes, capture_output=True, text=True, check=False)
    try:
        committed = json.loads(result.stdout) if result.returncode == 0 else None
    except json.JSONDecodeError:
        committed = None
    if committed != expected or git_command.output(["status", "--porcelain", "--", tracked], notes):
        raise _next_action.ActionableError(
            f"{notes / tracked}の保存内容をcommitで確認できない", next_action="private-notesの作業ツリーとcommitを確認する"
        )


def update_shared_settings(
    path: pathlib.Path,
    update: Callable[[dict[str, str]], dict[str, str]],
    *,
    allow_offline: bool = False,
    read_values: Callable[[pathlib.Path], dict[str, str]] = _settings.load_shared_settings,
    notes_root: pathlib.Path | None = None,
) -> bool:
    notes = notes_root or path.parent
    tracked = path.relative_to(notes).as_posix()
    next_action = f"{notes}のGit同期の状態を確認し、未同期の変更を解消してから再実行する"
    try:
        with background_sync.exclusive(notes), wi_sync.repo_lock(notes):
            remote = git_sync.has_remote(notes)
            if remote:
                reachable = _sync(notes, path, allow_offline=allow_offline)
            else:
                wi_sync.ensure_mutation_allowed(notes)
                reachable = False
            if git_command.output(["status", "--porcelain", "--ignored=matching", "--", tracked], notes):
                raise _next_action.ActionableError(
                    Check.DATA.explain(f"{path}に未保存の変更がある"), next_action="共有設定のGit作業ツリーを確認する"
                )
            current = read_values(path)
            changed = update(dict(current))
            if changed.get(_REPOSITORIES) != current.get(_REPOSITORIES):
                config_repository_readers.require_compatible_readers()
            if changed != current:
                commit_values(path, changed, "chore: update shared agent settings", notes_root=notes_root)
            if reachable:
                reachable = _push_pending(notes, allow_offline=allow_offline)
            if allow_offline or not remote:
                _verify_committed(notes, tracked, changed)
            if remote and (not reachable or git_sync.push_was_deferred(notes)):
                if not allow_offline:
                    raise _next_action.ActionableError(
                        f"{path}はローカルに保存したが共有先へ同期できていない", next_action=next_action
                    )
                outcome.report_warning(
                    f"{path}はローカルにcommitしたが、共有先への送信を保留した",
                    next_action="private-notesへ接続できる状態で`atk wi commit`を実行し、残ったcommitを送る。",
                )
    except git_sync.RebaseInProgressError as error:
        raise _next_action.ActionableError(str(error), next_action=error.next_action) from error
    except subprocess.SubprocessError as error:
        raise _next_action.ActionableError(f"{path}の保存・同期に失敗した: {error}", next_action=next_action) from error
    except filelock.Timeout as error:
        raise _next_action.ActionableError(
            f"{path}を保存できない: private-notesの裏の同期が終わらない", next_action="裏の同期の終了を待って再実行する"
        ) from error
    return changed != current
