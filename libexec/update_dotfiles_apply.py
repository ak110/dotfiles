"""取得した上流を、未commitの変更を外さずに作業ツリーへ反映する。

ほかの人やエージェントが同時に編集しうるため、行き先は作業ツリーの外で先に決め、作業ツリーは`git read-tree -m -u`だけで動かす。
この操作は、書き換えるファイルに記録と違う内容があれば、何も変えずに断る。
OSのGit（2.34.1）でも動くよう、合成は`git merge-tree --write-tree`でなく、使い捨ての作業ツリーで行う。
pyfltr: allow-comment(判断の理由)
"""

import contextlib
import os
import pathlib
import shutil
import time
from collections.abc import Generator

import update_dotfiles_process
import update_dotfiles_runtime
import update_dotfiles_stashing

_NO_OBJECT = "0" * 40


class _Stopped(Exception):
    pass


def apply_upstream(branch: str, upstream: str) -> int:
    try:
        return _apply(branch, upstream)
    except _Stopped as stopped:
        update_dotfiles_stashing.record_git_recovery(str(stopped))
        return 1


def _commit(revision: str, *, worktree: pathlib.Path | None = None) -> str:
    oid = update_dotfiles_process.git_value("rev-parse", "--verify", f"{revision}^{{commit}}", plugin=worktree)
    if oid is None:
        raise _Stopped(f"{revision}のcommitを解決できません。update-dotfiles logsでGitのエラーを確認してください。")
    return oid


def _apply(branch: str, upstream: str) -> int:
    head, upstream_head = _commit("HEAD"), _commit(upstream)
    target = _with_local_commits(head, upstream, upstream_head)
    if target == head:
        return 0
    if target is not None and _move(head, target, commit=target, head=head):
        return 0

    suffix = f"{time.time_ns()}-{os.getpid()}"
    recovery_branch = f"update-dotfiles-recovery-{suffix}"
    if target is None:
        _keep_original(recovery_branch, head)
        if not _hides_ignored(head, upstream_head) and _move(head, upstream_head, commit=upstream_head, head=head):
            _report_recovery(branch, upstream, recovery_branch, None)
            return 0
        if update_dotfiles_process.git_value("status", "--porcelain=v1", "--untracked-files=all") == "":
            raise _refused(upstream, recovery_branch)
    copied = update_dotfiles_stashing.copy_worktree(f"update-dotfiles-{suffix}")
    if copied is None:
        return 1
    ref, everything = copied
    try:
        merged = _merge_changes(ref, target) if target is not None else None
        if merged is not None and target is not None:
            result, index = merged
            moved = _move(f"{ref}^{{tree}}", result, commit=target, head=head, index=index)
        else:
            if target is not None:
                _keep_original(recovery_branch, head)
            moved = not _hides_ignored(everything, upstream_head) and _move(
                everything, upstream_head, commit=upstream_head, head=head, index=upstream_head
            )
    except BaseException:
        update_dotfiles_stashing.record_git_recovery(
            f"更新を途中で止めました。更新前の未コミット変更の写しは{ref}にあります。git statusで作業ツリーを確かめ、"
            f"足りない内容があれば`git stash show -p --include-untracked {ref}`から取り出してください。"
        )
        raise
    if not moved:
        update_dotfiles_stashing.drop_worktree(ref)
        raise _refused(upstream, recovery_branch if merged is None else None)
    if merged is None:
        _report_recovery(branch, upstream, recovery_branch, ref)
        return 0
    if not update_dotfiles_stashing.drop_worktree(ref):
        raise _Stopped(
            f"未コミット変更は更新と合わせて作業ツリーに残していますが、更新前の写しの回収は未完了です: {ref}。"
            f"atk worktree-stash drop {ref}で再試行してください。"
        )
    print("更新と同じファイルにある未コミット変更を、更新と合わせました。")
    return 0


def _refused(upstream: str, recovery_branch: str | None) -> _Stopped:
    if recovery_branch is not None:
        update_dotfiles_process.run_git_change("branch", "-D", recovery_branch, quiet=True)
    return _Stopped(
        "更新が書き換えるファイルに、反映の直前の編集か、Gitの無視対象のファイルがあるため、作業ツリーを変えずに更新をやめました。"
        f"`git diff --name-only HEAD {upstream}`が示すファイルの編集を終え、"
        "無視対象のファイルは別の場所へ移してから、update-dotfilesを再実行してください。"
    )


def _keep_original(recovery_branch: str, head: str) -> None:
    if not update_dotfiles_process.run_git_change("branch", recovery_branch, head):
        raise _Stopped(
            "復旧用branchを保存できなかったため、作業ツリーを変えずに更新をやめました。"
            f"git branch {recovery_branch} {head}が失敗する原因を解消してからupdate-dotfilesを再実行してください。"
        )


def _report_recovery(branch: str, upstream: str, recovery_branch: str, ref: str | None) -> None:
    if ref is not None:
        update_dotfiles_stashing.record_git_recovery(
            f"未コミット内容が更新と競合しました。未コミット内容は{ref}から復旧できます。"
            "変更の採否がユーザーにしか決められない競合は、退避を保持したまま判断を求める。"
        )
    update_dotfiles_stashing.record_git_recovery(
        f"競合から回復し、{branch}を{upstream}へ更新しました。更新前に戻す場合: `git switch {recovery_branch}`"
        + (f"。未コミット変更の復元: `git stash apply --index {ref}`" if ref else "")
    )


def _with_local_commits(head: str, upstream: str, upstream_head: str) -> str | None:
    """`git pull --rebase`と同じcommitの並びにする。Noneは競合を表す。 pyfltr: allow-comment(判断の理由)"""
    git_value = update_dotfiles_process.git_value
    base = git_value("merge-base", upstream_head, head)
    if base == head:
        return upstream_head
    if (
        base == upstream_head
        and git_value("merge-base", "--fork-point", upstream, head) in {None, upstream_head}
        and git_value("rev-list", "--min-parents=2", f"{upstream_head}..{head}") == ""
    ):
        return head
    with _temporary_worktree(head) as worktree:
        if update_dotfiles_process.run_git_change("rebase", "--quiet", "--fork-point", upstream, worktree=worktree, quiet=True):
            return _commit("HEAD", worktree=worktree)
        git_dir = pathlib.Path(git_value("rev-parse", "--absolute-git-dir", plugin=worktree) or worktree)
        if not any((git_dir / name).exists() for name in ("rebase-merge", "rebase-apply")):
            raise _Stopped("手元だけのcommitを上流へ載せ直せません。update-dotfiles logsでGitのエラーを確認してください。")
    return None


def _merge_changes(ref: str, target: str) -> tuple[str, str] | None:
    """作業ツリーとindexの合成後のtreeを返す。Noneは競合を表す。 pyfltr: allow-comment(判断の理由)"""
    changes = _commit(ref)
    with _temporary_worktree(target) as worktree:
        if not update_dotfiles_process.run_git_change("stash", "apply", "--index", "--quiet", changes, worktree=worktree):
            return None
        merged = update_dotfiles_process.git_value("stash", "create", plugin=worktree)
    if merged is None:
        raise _Stopped("更新と合わせた内容を保存できません。update-dotfiles logsでGitのエラーを確認してください。")
    return (f"{merged}^{{tree}}", f"{merged}^2^{{tree}}") if merged else (target, target)


@contextlib.contextmanager
def _temporary_worktree(commit: str) -> Generator[pathlib.Path]:
    """強制終了で残っても次の更新が片付けられるよう、場所を固定する。 pyfltr: allow-comment(判断の理由)"""
    root = update_dotfiles_runtime.DOTFILES_ROOT
    git_dir = update_dotfiles_process.git_value("rev-parse", "--absolute-git-dir")
    if git_dir is None:
        raise _Stopped("Gitのディレクトリを解決できません。git statusで状態を確認してください。")
    path = pathlib.Path(git_dir) / "update-dotfiles-worktree"
    shutil.rmtree(path, ignore_errors=True)
    change = update_dotfiles_process.run_git_change
    # 作成の途中でGitが止まった登録は錠が残り、`--force`を2回付けた時だけ作り直せる。 pyfltr: allow-comment(外部制約)
    if not change("worktree", "add", "--quiet", "--force", "--force", "--detach", str(path), commit, worktree=root):
        raise _Stopped(f"合成に使う作業ツリーを作れません。{path}の書込権限と空き容量を確認してください。")
    try:
        yield path
    finally:
        change("worktree", "remove", "--force", str(path), worktree=root, quiet=True)


def _move(base: str, result: str, *, commit: str, head: str, index: str | None = None) -> bool:
    """作業ツリーを`base`から`result`へ動かす。書き換えるファイルに`base`と違う内容があれば、何も変えずにFalseを返す。

    途中で止まってもindexを元のまま残すため、写しのindexで進め、終えてから置き換える。
    HEADはindexの後に進める。逆の順では、間で止まると上流の変更を打ち消す差分がindexに残り、次の更新でも消えない。
    pyfltr: allow-comment(判断の理由)
    """
    change = update_dotfiles_process.run_git_change
    original, publish = update_dotfiles_runtime.update_index, update_dotfiles_runtime.publish_index
    if original is None or publish is None:
        raise RuntimeError("Git更新にはindexの所有が必要です")
    working = original.with_name(original.name + "-move")
    shutil.copy2(original, working)
    update_dotfiles_runtime.update_index = working
    try:
        # `-i`がないと、合成の前と違うファイルを理由に断る。 pyfltr: allow-comment(外部制約)
        if index is not None and not change("read-tree", "-m", "-i", base):
            return False
        change("update-index", "-q", "--refresh", quiet=True)
        if not _movable(base, result):
            if index is not None:
                return False
            _accept_written(base, result)
            if not _movable(base, result):
                return False
        failure = _Stopped(
            "作業ツリーへの反映が途中で失敗しました。Gitのエラーが示すファイルの編集・使用・権限の問題を解消してから、"
            "update-dotfilesを再実行してください。"
        )
        if not (change("read-tree", "-m", "-u", base, result) and (index is None or change("read-tree", "-m", "-i", index))):
            raise failure
        change("update-index", "-q", "--refresh", quiet=True)
        shutil.copy2(working, original)
        publish(working)
        if not change("update-ref", "-m", "update-dotfiles", "HEAD", commit, head):
            raise failure
        return True
    finally:
        update_dotfiles_runtime.update_index = original
        for path in (working, working.with_name(working.name + ".lock")):
            path.unlink(missing_ok=True)


def _hides_ignored(base: str, result: str) -> bool:
    """`git read-tree -u`は無視対象のファイルを断らずに上書きする。 pyfltr: allow-comment(外部制約)"""
    added = update_dotfiles_process.git_value(
        "diff-tree", "-r", "-z", "--no-renames", "--name-only", "--diff-filter=A", base, result, strip=False
    )
    return any(path and os.path.lexists(update_dotfiles_runtime.DOTFILES_ROOT / path) for path in (added or "").split("\0"))


def _movable(base: str, result: str) -> bool:
    return update_dotfiles_process.run_git_change("read-tree", "-m", "-u", "--dry-run", base, result, quiet=True)


def _accept_written(base: str, result: str) -> None:
    """反映の途中で強制終了した更新が書いたファイルを、反映済みとして扱う。 pyfltr: allow-comment(判断の理由)"""
    git_value = update_dotfiles_process.git_value
    status = git_value("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", strip=False)
    raw = git_value("diff-tree", "-r", "-z", "--no-renames", "--raw", base, result, strip=False)
    if not status or not raw:
        return
    unstaged = {entry[3:] for entry in status.split("\0") if entry[:2] in {" M", " D", "??"}}
    fields = raw.split("\0")
    wanted = {path: header.split(" ")[3] for header, path in zip(fields[::2], fields[1::2], strict=False) if path in unstaged}
    root = update_dotfiles_runtime.DOTFILES_ROOT
    present = [path for path in wanted if (root / path).is_file() and "\n" not in path]
    hashed = git_value("hash-object", "--stdin-paths", data="".join(f"{path}\n" for path in present)) if present else ""
    current = dict(zip(present, (hashed or "").split(), strict=False))
    written = [path for path, oid in wanted.items() if oid == current.get(path, _NO_OBJECT if path not in present else None)]
    if written:
        update_dotfiles_process.run_git_change(
            "update-index", "--add", "--remove", "-z", "--stdin", data="".join(f"{path}\0" for path in written), quiet=True
        )
