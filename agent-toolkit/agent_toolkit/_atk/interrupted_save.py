"""private-notesの設定ファイルの保存が途中で止まった時に、残った差分を次の保存と同期で片付ける。

作業ツリーを書き換える前に、保存する内容をindexへ載せる。
途中で止まれば、作業ツリーと同じ内容がindexに残るので、手で編集した差分（indexに載らない）と区別できる。
pyfltr: allow-comment
"""

from __future__ import annotations

import pathlib
import subprocess

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.config_settings import SHARED_SETTINGS_FILENAME
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._git import command as git_command

_PATHS = (SHARED_SETTINGS_FILENAME, "atk-repository-short-names", "atk-repository-publishers", "research-subscriptions.json")
_COMMIT_MESSAGE = "chore: complete interrupted settings save"


def write(notes: pathlib.Path, path: pathlib.Path, content: str) -> None:
    """`content`をindexへ載せてから`path`へ書く。呼び出し元は続けてcommitする。  pyfltr: allow-comment"""
    tracked = path.relative_to(notes).as_posix()
    data = content.encode("utf-8")
    blob = git_command.run(
        ["hash-object", "-w", "--stdin", "--path", tracked], notes, input=data, capture_output=True, check=True
    ).stdout.decode()
    git_command.run(
        ["update-index", "--add", "--cacheinfo", f"100644,{blob.strip()},{tracked}"], notes, capture_output=True, check=True
    )
    atomic_write(path, data)


def undo(notes: pathlib.Path, path: pathlib.Path) -> None:
    """保存に失敗したファイルを、最後にcommitした内容へ戻す。  pyfltr: allow-comment"""
    tracked = path.relative_to(notes).as_posix()
    git_command.run(["reset", "--quiet", "--", tracked], cwd=notes, check=True)
    if git_command.output(["ls-files", "--", tracked], notes):
        git_command.run(["restore", "--worktree", "--", tracked], cwd=notes, check=True)
    else:
        path.unlink(missing_ok=True)


def settle(notes: pathlib.Path) -> None:
    """途中で止まった保存を、`repo_lock`の保持中に片付ける。

    書き終えていた内容はcommitし、書く前に止まった保存は取り消す。
    止まった後に手で編集されたファイルには触れない。  pyfltr: allow-comment
    """
    try:
        staged = _changed(notes, "--cached", "--", *_PATHS)
    except subprocess.CalledProcessError:
        # Gitの保存先として読めなければ片付けるものはなく、原因は続く同期が示す。  pyfltr: allow-comment
        return
    # rebaseの途中のindexは、載せ直すcommitの内容であり、止まった保存ではない。  pyfltr: allow-comment
    if not staged or git_sync.is_rebase_in_progress(notes):
        return
    edited = _changed(notes, "--", *staged)
    if edited:
        unwritten = sorted(edited - _changed(notes, "HEAD", "--", *edited))
        if unwritten:
            git_command.run(["reset", "--quiet", "--", *unwritten], cwd=notes, check=True)
    if written := sorted(staged - edited):
        git_command.run(["commit", "--quiet", "-m", _COMMIT_MESSAGE, "--", *written], notes, capture_output=True, check=True)


def _changed(notes: pathlib.Path, *args: str) -> set[str]:
    names = git_command.output(["diff", "--name-only", "--no-renames", "-z", *args], notes)
    return {name for name in names.split("\0") if name}


def edited_next_action(notes: pathlib.Path, tracked: str) -> str:
    return (
        f"`git -C {notes} diff HEAD -- {tracked}`で変更を確かめ、残すなら`atk wi commit`、"
        f"戻すなら`git -C {notes} restore --staged --worktree -- {tracked}`を実行してから、同じ操作をやり直す"
    )
