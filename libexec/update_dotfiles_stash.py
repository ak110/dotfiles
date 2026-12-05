"""更新元checkoutの退避実装を、update-dotfilesと同じPython環境で実行する。

退避操作に必要な依存はupdate-dotfilesが既に持つ。更新前の保護処理でuvの依存同期と
atk全体の起動前処理を繰り返すことを避け、Gitの退避ロックと共有GC保護は共通実装へ委ねる。
"""

import argparse
import dataclasses
import datetime
import json
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "agent-toolkit"))

from agent_toolkit._atk import outcome, worktree_stash  # noqa: E402  # pylint: disable=wrong-import-position,import-error
from agent_toolkit._common import file_lock, private_notes  # noqa: E402  # pylint: disable=wrong-import-position,import-error
from agent_toolkit._git import command as git_command  # noqa: E402  # pylint: disable=wrong-import-position,import-error

RETENTION = datetime.timedelta(days=7)

_STASH_PREFIX = "refs/worktree/"
_BRANCH_PREFIX = "refs/heads/"
_STASH_LABEL = "update-dotfiles-*"
_BRANCH_NAME = "update-dotfiles-recovery-*"
_NOTICES = "update-dotfiles-backup-notices.json"


@dataclasses.dataclass(frozen=True)
class Backup:
    identifier: str
    key: str
    refs: tuple[tuple[str, str], ...]
    is_branch: bool


def _git_output(arguments: list[str], worktree: pathlib.Path, *, input_text: str | None = None) -> str | None:
    result = git_command.run(arguments, worktree, capture_output=True, text=True, input=input_text)
    if result.returncode != 0 or result.stderr:
        outcome.report_failure(
            f"更新時の退避を確認できませんでした: {result.stderr.strip()}",
            next_action="git statusとupdate-dotfiles logsで原因を確認してから再実行してください。",
        )
        return None
    return result.stdout


def _created_oid(ref: str, worktree: pathlib.Path) -> str | None:
    result = git_command.run(["reflog", "show", "--format=%H", ref, "--"], worktree, capture_output=True, text=True)
    lines = result.stdout.split() if result.returncode == 0 else []
    return lines[-1] if lines else None


def collect(output: str, protection_prefix: str, worktree: pathlib.Path) -> tuple[list[Backup], list[str]]:
    stashes: dict[str, dict[str, str]] = {}
    backups: list[Backup] = []
    for line in output.splitlines():
        ref, oid, checked_out = line.split(" ", 2)
        if ref.startswith(_BRANCH_PREFIX):
            if checked_out or _created_oid(ref, worktree) != oid:
                continue
            backups.append(Backup(ref.removeprefix(_BRANCH_PREFIX), ref, ((ref, oid),), is_branch=True))
            continue
        label = ref.removeprefix(protection_prefix).removeprefix(_STASH_PREFIX)
        stashes.setdefault(label, {})[ref] = oid
    conflicts: list[str] = []
    for label, refs in stashes.items():
        if len(set(refs.values())) > 1:
            conflicts.append(_STASH_PREFIX + label)
            continue
        pairs = tuple(sorted(refs.items(), reverse=True))
        backups.append(Backup(_STASH_PREFIX + label, protection_prefix + label, pairs, is_branch=False))
    return backups, conflicts


def _load_notices(path: pathlib.Path) -> dict[str, datetime.datetime]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError, ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    notices = {}
    for key, value in data.items():
        try:
            notices[key] = datetime.datetime.fromisoformat(value)
        except TypeError, ValueError:
            continue
    return notices


def _save_notices(path: pathlib.Path, notices: dict[str, datetime.datetime]) -> None:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        json.dump({key: value.isoformat() for key, value in notices.items()}, stream, ensure_ascii=False, indent=2)
    os.replace(stream.name, path)


def _notice(kept: list[Backup], first_notice: datetime.datetime) -> str:
    stash = next((backup.identifier for backup in kept if not backup.is_branch), None)
    branch = next((backup.identifier for backup in kept if backup.is_branch), None)
    actions: list[str] = []
    if stash is not None:
        actions.append(
            f"未コミット内容は git stash show -p --include-untracked {stash} で確認し、"
            f"git stash apply --index {stash} で取り出し、不要なら atk worktree-stash drop {stash} で削除する"
        )
    if branch is not None:
        actions.append(
            f"元のcommitは git switch {branch} で戻し（commitを積んだ回復branchは自動削除しない）、"
            f"不要なら git branch -D {branch} で削除する"
        )
    return (
        f"update-dotfilesが残した退避が{len(kept)}件ある（最初の通知 {first_notice.astimezone():%Y-%m-%d}、"
        f"通知から{RETENTION.days}日で自動削除）。"
        + "。".join(actions)
        + f"。一覧は git for-each-ref '{_STASH_PREFIX}{_STASH_LABEL}' '{_BRANCH_PREFIX}{_BRANCH_NAME}' で確認する。"
    )


def _sweep(worktree: pathlib.Path, protection_prefix: str, notices_path: pathlib.Path, now: datetime.datetime) -> int:
    output = _git_output(
        [
            "for-each-ref",
            "--format=%(refname) %(objectname) %(worktreepath)",
            _STASH_PREFIX + _STASH_LABEL,
            protection_prefix + _STASH_LABEL,
            _BRANCH_PREFIX + _BRANCH_NAME,
        ],
        worktree,
    )
    if output is None:
        return 1
    backups, conflicts = collect(output, protection_prefix, worktree)
    recorded = _load_notices(notices_path)
    noticed = {backup.key: recorded.get(backup.key, now) for backup in backups}
    expired = [backup for backup in backups if now - noticed[backup.key] > RETENTION]
    kept = [backup for backup in backups if now - noticed[backup.key] <= RETENTION]
    if expired:
        commands = [f"delete {ref} {oid}" for backup in expired for ref, oid in backup.refs]
        transaction = "\n".join(("start", *commands, "prepare", "commit", ""))
        if _git_output(["update-ref", "--stdin"], worktree, input_text=transaction) is None:
            return 1
        print(
            f"通知から{RETENTION.days}日を過ぎた退避{len(expired)}件を削除した: "
            + ", ".join(backup.identifier for backup in expired)
        )
    others = {key: value for key, value in recorded.items() if not key.startswith((protection_prefix, _BRANCH_PREFIX))}
    _save_notices(notices_path, others | {backup.key: noticed[backup.key] for backup in kept})
    if kept:
        print(_notice(kept, min(noticed[backup.key] for backup in kept)))
    if conflicts:
        outcome.report_failure(
            f"退避と共有保護が別の内容を指すため削除しなかった: {', '.join(conflicts)}",
            next_action=(
                "git for-each-ref refs/worktree/ refs/atk/worktree-stash/で両参照を確認し、要る内容を取り出してから削除する"
            ),
        )
        return 1
    return 0


def sweep(*, cwd: pathlib.Path | None = None, now: datetime.datetime | None = None) -> int:
    worktree = (cwd or pathlib.Path.cwd()).resolve()
    if worktree_stash._is_queue_repository(worktree, private_notes.default_private_notes()):  # pylint: disable=protected-access
        outcome.report_failure(
            worktree_stash._QUEUE_REPOSITORY_ERROR,  # pylint: disable=protected-access
            next_action=worktree_stash._QUEUE_REPOSITORY_NEXT_ACTION,  # pylint: disable=protected-access
        )
        return 2
    common_dir = worktree_stash._common_dir(worktree)  # pylint: disable=protected-access
    if common_dir is None:
        return 1
    protection_prefix = worktree_stash._protection_ref(_STASH_PREFIX, worktree, common_dir)  # pylint: disable=protected-access
    if protection_prefix is None:
        return 1
    try:
        with (common_dir / worktree_stash._LOCK_NAME).open("a+", encoding="utf-8") as lock_file:  # pylint: disable=protected-access
            file_lock.acquire_lock(lock_file)
            try:
                return _sweep(worktree, protection_prefix, common_dir / _NOTICES, now or datetime.datetime.now(datetime.UTC))
            finally:
                file_lock.release_lock(lock_file)
    except OSError as error:
        outcome.report_failure(
            f"更新時の退避を整理できませんでした: {error}",
            next_action="update-dotfiles logsでロックやGitの起動失敗の原因を確認してから再実行してください。",
        )
        return 1


def main(argv: list[str] | None = None) -> int:
    outcome.force_utf8_stdio()
    arguments = sys.argv[1:] if argv is None else argv
    if arguments == ["sweep"]:
        return sweep()
    parser = argparse.ArgumentParser(description=__doc__)
    worktree_stash.build_parser(parser)
    return worktree_stash.dispatch(parser.parse_args(arguments), private_notes=private_notes.default_private_notes())


if __name__ == "__main__":
    raise SystemExit(main())
