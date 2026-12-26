"""取得した上流を、未コミットの変更を外さずに作業ツリーへ反映する。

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


class _IgnoredInTheWay(_Stopped):
    pass


class _LocalConflict(Exception):
    def __init__(self, files: list[str]) -> None:
        super().__init__()
        self.files = files


def apply_upstream(branch: str, upstream: str) -> int:
    try:
        return _apply(branch, upstream)
    except _Stopped as stopped:
        update_dotfiles_stashing.record_git_recovery(str(stopped))
        return 1


def keeps_ignored_files(base: str, result: str) -> bool:
    try:
        _refuse_hidden_ignored(base, result)
    except _Stopped as stopped:
        update_dotfiles_stashing.record_git_recovery(str(stopped))
        return False
    return True


def _commit(revision: str, *, worktree: pathlib.Path | None = None) -> str:
    oid = update_dotfiles_process.git_value("rev-parse", "--verify", f"{revision}^{{commit}}", plugin=worktree)
    if oid is None:
        raise _Stopped(f"{revision}のコミットを解決できません。update-dotfiles logsでGitのエラーを確認してください。")
    return oid


def _apply(branch: str, upstream: str) -> int:
    head, upstream_head = _commit("HEAD"), _commit(upstream)
    target, conflicted = None, None
    try:
        target = _with_local_commits(head, upstream, upstream_head)
    except _LocalConflict as conflict:
        conflicted = conflict.files
    if target == head:
        return 0
    if target is not None and _move(head, target, commit=target, head=head):
        return 0

    suffix = f"{time.time_ns()}-{os.getpid()}"
    recovery_branch = f"update-dotfiles-recovery-{suffix}"
    if target is None:
        _keep_original(recovery_branch, head)
        try:
            moved = _move(head, upstream_head, commit=upstream_head, head=head)
        except _IgnoredInTheWay:
            _discard_branch(recovery_branch)
            raise
        if moved:
            _report_local_commits(branch, upstream, recovery_branch, conflicted)
            return 0
        if update_dotfiles_process.git_value("status", "--porcelain=v1", "--untracked-files=all") == "":
            _discard_branch(recovery_branch)
            raise _edited_just_before()
    copied = update_dotfiles_stashing.copy_worktree(f"update-dotfiles-{suffix}")
    if copied is None:
        return 1
    ref, everything = copied
    merged, moving = None, False
    try:
        merged = _merge_changes(ref, target) if target is not None else None
        if merged is not None and target is not None:
            result, index = merged
            moving = True
            moved = _move(f"{ref}^{{tree}}", result, commit=target, head=head, index=index)
        else:
            if target is not None:
                _keep_original(recovery_branch, head)
            moving = True
            moved = _move(everything, upstream_head, commit=upstream_head, head=head, index=upstream_head)
    except _IgnoredInTheWay:
        update_dotfiles_stashing.drop_worktree(ref)
        if merged is None:
            _discard_branch(recovery_branch)
        raise
    except BaseException:
        if moving:
            update_dotfiles_stashing.record_git_recovery(
                f"更新前の未コミット変更は、写し{ref}にもあります（確認: `git stash show -p --include-untracked {ref}`）。"
            )
        else:
            update_dotfiles_stashing.drop_worktree(ref)
        raise
    if not moved:
        update_dotfiles_stashing.drop_worktree(ref)
        if merged is None:
            _discard_branch(recovery_branch)
        raise _edited_just_before()
    if merged is None:
        _report_local_commits(branch, upstream, recovery_branch, conflicted)
        _report_changes(branch, recovery_branch, ref)
        return 0
    if not update_dotfiles_stashing.drop_worktree(ref):
        raise _Stopped(
            "Gitの更新は終わり、未コミット変更も作業ツリーに残っていますが、使い終えた写しを削除できなかったため、"
            "設定の反映へは進みませんでした。"
            f"`atk worktree-stash drop {ref}`で削除してから、update-dotfilesを再実行してください。"
        )
    print("更新と同じファイルにある未コミット変更を、更新と合わせました。")
    return 0


def _discard_branch(branch: str) -> None:
    update_dotfiles_process.run_git_change("branch", "-D", branch, quiet=True)


def _edited_just_before() -> _Stopped:
    return _Stopped(
        "更新が書き換えるファイルが反映の直前に編集されたため、作業ツリーを変えずに更新をやめました。"
        "編集が終わってから、update-dotfilesを再実行してください。"
    )


def _keep_original(recovery_branch: str, head: str) -> None:
    if not update_dotfiles_process.run_git_change("branch", recovery_branch, head):
        raise _Stopped(
            "復旧用ブランチを保存できなかったため、作業ツリーを変えずに更新をやめました。"
            f"git branch {recovery_branch} {head}が失敗する原因を解消してからupdate-dotfilesを再実行してください。"
        )


def _report_local_commits(branch: str, upstream: str, recovery_branch: str, conflicted: list[str] | None) -> None:
    commits = update_dotfiles_process.git_value("log", "--format=%h %s", f"{upstream}..{recovery_branch}")
    if not commits:
        return
    reason = (
        "手元のコミットが更新と競合したため、"
        if conflicted is not None
        else "未コミット変更が更新と競合したため、手元のコミットも"
    )
    files = f"競合したファイル: {'、'.join(conflicted)}。" if conflicted else ""
    update_dotfiles_stashing.record_git_recovery(
        f"{reason}{branch}から外してブランチ{recovery_branch}に残し、"
        f"{branch}を{upstream}に合わせました。外したコミット: {'、'.join(commits.splitlines())}。{files}"
        f"{branch}へ入れ直す場合: `git cherry-pick --no-merges {upstream}..{recovery_branch}`を実行し、"
        "止まった時は、競合を直すなど`git status`の案内に従ってください。"
    )


def _report_changes(branch: str, recovery_branch: str, ref: str) -> None:
    # `git stash apply`は、同じ名前のファイルがある未追跡のファイルを戻さない。 pyfltr: allow-comment(外部制約)
    git_value = update_dotfiles_process.git_value
    untracked = git_value("rev-parse", "--verify", "--quiet", f"{ref}^3")
    same_names = untracked and git_value(
        "diff-tree", "-r", "-z", "--no-renames", "--name-only", "--diff-filter=MT", untracked, "HEAD", strip=False
    )
    left = "、".join(path for path in (same_names or "").split("\0") if path)
    by_hand = (
        f"ただし{left}は、更新で同じ名前のファイルが加わったため、このコマンドでは戻りません。"
        f'`git show "{ref}^3:<ファイル名>"`で自分の内容を取り出し、更新後のファイルと合わせてください。'
        if left
        else ""
    )
    update_dotfiles_stashing.record_git_recovery(
        f"未コミット変更が更新と競合したため、競合していないファイルの変更も含めて全部を作業ツリーから外し、写し{ref}に残しました。"
        f"更新後の{branch}へ戻す場合: `git stash apply {ref}`を実行し、競合の印が入ったファイルを直してください。{by_hand}"
        f"更新前の状態へ戻す場合: `git switch {recovery_branch}`の後に`git stash apply --index {ref}`を実行してください。"
        "ほかの人の変更でどちらを残すか決められない時は、写しを残したまま、その人へ確かめてください。"
    )


def _with_local_commits(head: str, upstream: str, upstream_head: str) -> str:
    """`git pull --rebase`と同じコミットの並びにする。 pyfltr: allow-comment(判断の理由)"""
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
            raise _Stopped("手元だけのコミットを上流へ載せ直せません。update-dotfiles logsでGitのエラーを確認してください。")
        unmerged = git_value("diff", "--name-only", "-z", "--diff-filter=U", plugin=worktree, strip=False) or ""
        raise _LocalConflict([path for path in unmerged.split("\0") if path])


def _merge_changes(ref: str, target: str) -> tuple[str, str] | None:
    """作業ツリーとインデックスの合成後のツリーを返す。Noneは競合を表す。 pyfltr: allow-comment(判断の理由)"""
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
    無視対象のファイルを上書きする時は、何も変えずに`_IgnoredInTheWay`を送出する。

    途中で止まってもインデックスを元のまま残すため、写しのインデックスで進め、終えてから置き換える。
    HEADはインデックスの後に進める。逆の順では、間で止まると上流の変更を打ち消す差分がインデックスに残り、次の更新でも消えない。
    pyfltr: allow-comment(判断の理由)
    """
    change = update_dotfiles_process.run_git_change
    original, publish = update_dotfiles_runtime.update_index, update_dotfiles_runtime.publish_index
    if original is None or publish is None:
        raise RuntimeError("Git更新にはインデックスの所有が必要です")
    working = original.with_name(original.name + "-move")
    shutil.copy2(original, working)
    update_dotfiles_runtime.update_index = working
    try:
        # `-i`がないと、合成の前と違うファイルを理由に断る。 pyfltr: allow-comment(外部制約)
        if index is not None and not change("read-tree", "-m", "-i", base):
            return False
        change("update-index", "-q", "--refresh", quiet=True)
        _refuse_hidden_ignored(base, result)
        if not _movable(base, result):
            if index is not None:
                return False
            _accept_written(base, result)
            if not _movable(base, result):
                return False
        failure = _Stopped(
            "上のGitのエラーが示すファイルの編集・使用・権限の問題を直してから、update-dotfilesを再実行してください。"
        )
        try:
            if not (
                change("read-tree", "-m", "-u", base, result) and (index is None or change("read-tree", "-m", "-i", index))
            ):
                raise failure
            change("update-index", "-q", "--refresh", quiet=True)
            shutil.copy2(working, original)
            publish(working)
            if not change("update-ref", "-m", "update-dotfiles", "HEAD", commit, head):
                raise failure
        except BaseException:
            update_dotfiles_stashing.record_git_recovery(
                "作業ツリーへの反映が途中で止まりました。次にupdate-dotfilesを実行すると、続きから反映します。"
                "それまでは、更新の内容がgit statusに未コミット変更として出るため、消したりコミットしたりしないでください。"
            )
            raise
        return True
    finally:
        update_dotfiles_runtime.update_index = original
        for path in (working, working.with_name(working.name + ".lock")):
            path.unlink(missing_ok=True)


def _refuse_hidden_ignored(base: str, result: str) -> None:
    """`git read-tree -u`も`git merge`も、無視対象のファイルを断らずに上書きする。 pyfltr: allow-comment(外部制約)"""
    git_value = update_dotfiles_process.git_value
    raw = git_value("diff-tree", "-r", "-z", "--no-renames", "--raw", "--diff-filter=A", base, result, strip=False)
    if raw is None:
        raise _Stopped("更新で加わるファイルを調べられません。update-dotfiles logsでGitのエラーを確認してください。")
    fields = raw.split("\0")
    added = {path: header.split(" ")[3] for header, path in zip(fields[::2], fields[1::2], strict=False)}
    root = update_dotfiles_runtime.DOTFILES_ROOT
    current = _hash_files([path for path in added if (root / path).is_file() and not (root / path).is_symlink()])
    in_the_way = {
        name
        for path, oid in added.items()
        if current.get(path) != oid
        for name in (path, *(parent.as_posix() for parent in pathlib.PurePosixPath(path).parents[:-1]))
        if os.path.lexists(root / name) and (name == path or not (root / name).is_dir() or (root / name).is_symlink())
    }
    if not in_the_way:
        return
    listed = git_value(
        "--literal-pathspecs",
        "ls-files",
        "-z",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--",
        *sorted(in_the_way),
        strip=False,
    )
    if listed is None:
        raise _Stopped("Gitの無視対象のファイルを調べられません。update-dotfiles logsでGitのエラーを確認してください。")
    if ignored := [path for path in listed.split("\0") if path]:
        raise _IgnoredInTheWay(
            f"Gitの無視対象のファイル（{'、'.join(ignored)}）を、更新で加わる同じ名前のファイルが上書きするため、"
            "作業ツリーを変えずに更新をやめました。別の場所へ移してから、update-dotfilesを再実行してください。"
        )


def _hash_files(paths: list[str]) -> dict[str, str]:
    named = [path for path in paths if "\n" not in path]
    if not named:
        return {}
    hashed = update_dotfiles_process.git_value("hash-object", "--stdin-paths", data="".join(f"{path}\n" for path in named))
    return dict(zip(named, (hashed or "").split(), strict=False))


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
    current = _hash_files(present)
    written = [path for path, oid in wanted.items() if oid == current.get(path, _NO_OBJECT if path not in present else None)]
    if written:
        update_dotfiles_process.run_git_change(
            "update-index", "--add", "--remove", "-z", "--stdin", data="".join(f"{path}\0" for path in written), quiet=True
        )
