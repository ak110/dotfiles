"""private-notesの設定ファイルを保存し、途中で止まった保存を次のGit操作の入口で片付ける。

作業ツリーを書き換える前に、保存するパス・内容の識別子・commitの件名をGitのディレクトリへ控え、commitの後に消す。
控えがなければ、stage済みでも人の変更なので触れない。
pyfltr: allow-comment
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import pathlib
import subprocess

from agent_toolkit._atk import git_sync_lock
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._git import command as git_command

_RECORD = "agent-toolkit-save.json"


def save(notes: pathlib.Path, path: pathlib.Path, content: str, message: str) -> None:
    """`content`を`path`へ書いてcommitする。失敗と中断では元の内容へ戻す。

    `git_sync.ensure_not_rebasing`を通した`repo_lock`の保持中に、`path`に未保存の変更がない状態で呼ぶ。
    pyfltr: allow-comment
    """
    tracked = path.relative_to(notes).as_posix()
    data = content.encode("utf-8")
    record = _record_path(notes)
    atomic_write(record, json.dumps({"path": tracked, "sha256": _digest(data), "message": message}), fsync=True)
    try:
        atomic_write(path, data)
        _commit(notes, tracked, message)
    except BaseException:
        _undo(notes, tracked)
        record.unlink()
        raise
    record.unlink()


def settle(notes: pathlib.Path) -> None:
    """控えの残る保存を片付ける。書き終えた内容はcommitし、書く前に止まった保存は取り消す。

    内容が控えと違えば、書く前か、後から人が編集したかなので触れない。
    `git_sync.ensure_not_rebasing`だけが呼び、同期の入口ごとには呼ばない。  pyfltr: allow-comment
    """
    if not (notes / ".git").exists():
        return
    record = _record_path(notes)
    if not record.exists():
        return
    try:
        git_sync_lock.assert_repo_lock_held(notes)
    except RuntimeError:
        # ロックの外からの確認では、動いている保存の控えかもしれない。  # pyfltr: allow-comment
        return
    try:
        saved = json.loads(record.read_text(encoding="utf-8"))
        tracked, digest, message = saved["path"], saved["sha256"], saved["message"]
    except ValueError, KeyError, TypeError:
        # 控えは作業ツリーより先に書き終えるので、読めない控えの保存はまだ何も書いていない。  # pyfltr: allow-comment
        record.unlink()
        return
    path = notes / tracked
    for leftover in path.parent.glob(f".{glob.escape(path.name)}.*.tmp"):
        leftover.unlink()
    with contextlib.suppress(FileNotFoundError):
        if _digest(path.read_bytes()) == digest:
            try:
                _commit(notes, tracked, message)
            except subprocess.CalledProcessError:
                # commitできない保存を残すと、以後の同期が全て止まる。  # pyfltr: allow-comment
                _undo(notes, tracked)
    record.unlink()


def _record_path(notes: pathlib.Path) -> pathlib.Path:
    directory = notes / ".git"
    if directory.is_dir():
        return directory / _RECORD
    return notes / git_command.output(["rev-parse", "--git-path", _RECORD], notes)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _commit(notes: pathlib.Path, tracked: str, message: str) -> None:
    git_command.run_quiet(["add", "--", tracked], notes)
    if git_command.run(["diff", "--cached", "--quiet", "--", tracked], cwd=notes, check=False).returncode:
        git_command.run_quiet(["commit", "-m", message, "--", tracked], notes)


def _undo(notes: pathlib.Path, tracked: str) -> None:
    git_command.run(["reset", "--quiet", "--", tracked], cwd=notes, check=True)
    if git_command.output(["ls-files", "--", tracked], notes):
        git_command.run(["restore", "--worktree", "--", tracked], cwd=notes, check=True)
    else:
        (notes / tracked).unlink(missing_ok=True)


def edited_next_action(notes: pathlib.Path, tracked: str) -> str:
    return (
        f"`git -C {notes} diff HEAD -- {tracked}`で変更を確かめ、残すなら`atk wi commit`、"
        f"戻すなら`git -C {notes} restore --staged --worktree -- {tracked}`を実行してから、同じ操作をやり直す"
    )
