from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Callable, Mapping

import filelock

from agent_toolkit._atk import config_settings as _settings
from agent_toolkit._atk import interrupted_save, outcome
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_repositories, config_repository_readers, git_sync, sync_record
lazy from agent_toolkit._atk.wi import background_sync
lazy from agent_toolkit._atk.wi import sync as wi_sync
lazy from agent_toolkit._git import command as git_command

_REPOSITORIES = "repositories"


def shared_write_path() -> pathlib.Path | None:
    return _settings.shared_storage_path()


def commit_values(
    path: pathlib.Path, values: Mapping[str, object], message: str, *, notes_root: pathlib.Path | None = None
) -> None:
    notes = notes_root or path.parent
    interrupted_save.save(notes, path, json.dumps(values, ensure_ascii=False, indent=2, sort_keys=True) + "\n", message)


def _sync(notes: pathlib.Path, path: pathlib.Path, *, allow_offline: bool = False) -> bool:
    del path
    if allow_offline:
        try:
            with sync_record.showing_failure(notes, "fetch"):
                wi_sync.run_git(["fetch"], notes)
        except subprocess.SubprocessError:
            return False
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


def _require_clean(notes: pathlib.Path, tracked: str) -> None:
    if git_command.output(["status", "--porcelain", "--ignored=matching", "--", tracked], notes):
        raise _next_action.ActionableError(
            Check.DATA.explain(f"{notes / tracked}に未保存の変更がある"),
            next_action=interrupted_save.edited_next_action(notes, tracked),
        )


def _verify_committed(notes: pathlib.Path, tracked: str, expected: Mapping[str, object]) -> None:
    result = git_command.run(["show", f"HEAD:{tracked}"], cwd=notes, capture_output=True, text=True, check=False)
    try:
        committed = json.loads(result.stdout) if result.returncode == 0 else None
    except json.JSONDecodeError:
        committed = None
    if committed != expected or git_command.output(["status", "--porcelain", "--", tracked], notes):
        raise _next_action.ActionableError(
            f"{notes / tracked}の保存内容をコミットで確認できない", next_action="private-notesの作業ツリーとコミットを確認する"
        )


def update_shared_settings(
    path: pathlib.Path,
    update: Callable[[dict[str, str]], dict[str, str]],
    *,
    allow_offline: bool = False,
    defer_accounts: bool = False,
    read_values: Callable[[pathlib.Path], dict[str, str]] | None = None,
    notes_root: pathlib.Path | None = None,
) -> bool:
    notes = notes_root or path.parent
    tracked = path.relative_to(notes).as_posix()
    next_action = f"{notes}のGit同期の状態を確認し、未同期の変更を解消してから再実行する"
    try:
        with background_sync.exclusive(notes), wi_sync.repo_lock(notes):
            wi_sync.ensure_mutation_allowed(notes)
            remote = git_sync.sharing_target(notes) is not None
            reachable = _sync(notes, path, allow_offline=allow_offline) if remote else False
            _require_clean(notes, tracked)
            if read_values is None:
                current, unknown = _settings.shared_settings_for_update(path, defer_accounts=defer_accounts)
            else:
                current, unknown = read_values(path), {}
            changed = update(dict(current))
            if changed.get(_REPOSITORIES) != current.get(_REPOSITORIES):
                config_repository_readers.require_compatible_readers()
                if _REPOSITORIES in current and _REPOSITORIES in changed:
                    changed[_REPOSITORIES] = config_repositories.preserve_unknown_attributes(
                        current[_REPOSITORIES], changed[_REPOSITORIES]
                    )
            saved = unknown | changed
            if changed != current:
                commit_values(path, saved, "chore: update shared agent settings", notes_root=notes_root)
            elif not remote:
                _require_clean(notes, tracked)
                return False
            if reachable:
                with git_sync.undisplaced([tracked]):
                    reachable = _push_pending(notes, allow_offline=allow_offline)
            if allow_offline or not remote:
                _verify_committed(notes, tracked, saved)
            if remote and (not reachable or git_sync.push_was_deferred(notes)):
                if not allow_offline:
                    raise _next_action.ActionableError(
                        f"{path}はローカルに保存したが共有先へ同期できていない", next_action=next_action
                    )
                outcome.report_warning(
                    f"{path}はローカルにコミットしたが、共有先への送信を保留した",
                    next_action="private-notesへ接続できる状態で`atk wi commit`を実行し、残ったコミットを送る。",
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
