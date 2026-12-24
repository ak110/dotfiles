"""未commitの内容をcommitへ写し、写した時と同じ内容のファイルだけを書き換える。  pyfltr: allow-comment

`git stash push`は、内容を保存した後に作業ツリー全体を片付けるため、その間に加わった編集と新しいファイルを消す。
ここでは写す処理と片付ける処理を分け、片付けはファイルごとに、直前の内容が写した内容と同じ時だけ行う。
同じ処理を逆向きに使い、途中で止まった片付けを元へ戻す。
"""

import contextlib
import errno
import hashlib
import os
import pathlib
import shutil
import stat
from collections.abc import Generator, Iterable

from agent_toolkit._common import private_directory as _private_directory
from agent_toolkit._git import command as _git_command
from agent_toolkit._git import environment as _git_environment

_GITLINK = "160000"
_IDENTITY = ("-c", "user.name=git stash", "-c", "user.email=git@stash")
"""名前の設定がない環境でも退避できるよう、`git stash`が代わりに使う名前と同じものを渡す。  pyfltr: allow-comment"""

type _Mark = tuple[int, str] | None


def _git(cwd: pathlib.Path, *args: str, index: pathlib.Path | None = None, data: bytes | None = None) -> bytes:
    env = None if index is None else _git_environment.repository_environment(GIT_INDEX_FILE=str(index))
    return _git_command.run([*args], cwd, check=True, capture_output=True, input=data, env=env).stdout


def _oid(cwd: pathlib.Path, *args: str, index: pathlib.Path | None = None) -> str:
    return _git(cwd, *args, index=index).decode().strip()


def _has(cwd: pathlib.Path, revision: str) -> bool:
    return _git_command.run(["rev-parse", "--verify", "--quiet", revision], cwd, capture_output=True).returncode == 0


def _top(worktree: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(os.fsdecode(_git(worktree, "rev-parse", "--show-toplevel").removesuffix(b"\n")))


@contextlib.contextmanager
def _scratch(worktree: pathlib.Path) -> Generator[pathlib.Path]:
    """一時のindexと、置き換えるファイルを作る場所。置き換えを1操作で終えるため、`.git`の中に作る。  pyfltr: allow-comment"""
    git_dir = _oid(worktree, "rev-parse", "--absolute-git-dir")
    path = _private_directory.make_temporary(git_dir, "worktree-stash-")
    try:
        yield path
    finally:
        # 残っても害のない一時の場所なので、消せないことを退避の失敗にしない。  pyfltr: allow-comment
        shutil.rmtree(path, ignore_errors=True)


def _join(paths: Iterable[str]) -> bytes:
    return b"".join(os.fsencode(path) + b"\0" for path in paths)


def _split(output: bytes) -> list[str]:
    return [os.fsdecode(path) for path in output.split(b"\0") if path]


def record(worktree: pathlib.Path, message: str) -> str | None:
    """作業ツリーを変えずに、`git stash push --include-untracked`と同じ形のcommitを作る。変更がなければNoneを返す。

    pyfltr: allow-comment
    """
    top = _top(worktree)
    tracked = _oid(top, "stash", "create")
    untracked = _git(top, "ls-files", "--others", "--exclude-standard", "-z")
    if not untracked:
        return tracked or None
    if tracked:
        tree, base, staged = (_oid(top, "rev-parse", f"{tracked}{part}") for part in ("^{tree}", "^1", "^2"))
    else:
        tree, base = (_oid(top, "rev-parse", revision) for revision in ("HEAD^{tree}", "HEAD"))
        staged = _oid(top, *_IDENTITY, "commit-tree", tree, "-p", base, "-m", f"index on {message}")
    with _scratch(top) as scratch:
        index = scratch / "index"
        _git(top, "update-index", "-z", "--add", "--remove", "--stdin", index=index, data=untracked)
        files = _oid(top, "write-tree", index=index)
    extra = _oid(top, *_IDENTITY, "commit-tree", files, "-m", f"untracked files on {message}")
    parents = [argument for parent in (base, staged, extra) for argument in ("-p", parent)]
    return _oid(top, *_IDENTITY, "commit-tree", tree, *parents, "-m", message)


def clear(worktree: pathlib.Path, stash: str) -> list[str]:
    """退避`stash`に写した内容を作業ツリーから外す。写した後に変わったため残したファイルを返す。  pyfltr: allow-comment"""
    base, saved = _oid(worktree, "rev-parse", f"{stash}^1^{{tree}}"), _saved_tree(worktree, stash)
    left = _replace(worktree, saved, base)
    _git(worktree, "reset", "--quiet")
    _refresh(worktree, base, saved)
    return left


def put_back(worktree: pathlib.Path, stash: str) -> list[str]:
    """`clear`が途中で止まっていても、外れた内容とindexを戻す。別の編集があるため戻さなかったファイルを返す。

    pyfltr: allow-comment
    """
    base, saved = _oid(worktree, "rev-parse", f"{stash}^1^{{tree}}"), _saved_tree(worktree, stash)
    left = _replace(worktree, base, saved)
    _git(worktree, "read-tree", "-m", "-i", f"{stash}^2^{{tree}}")
    _refresh(worktree, base, saved)
    return left


def _refresh(worktree: pathlib.Path, before: str, after: str) -> None:
    """書き換えたファイルについて、indexが持つ古い大きさを捨てて調べ直す。

    Gitは大きさだけで変更ありと決めることがあり、改行の変換で大きさが変わったファイルを変更ありと示す。
    pyfltr: allow-comment
    """
    top = _top(worktree)
    changed = set().union(*_changes(top, before, after))
    entries = [entry for entry in _split(_git(top, "ls-files", "--stage", "-z")) if entry.partition("\t")[2] in changed]
    _git(top, "update-index", "-z", "--index-info", data=_join(entries))
    # 作業ツリーに変更が残っていれば非0で終わるため、結果を見ない。  pyfltr: allow-comment
    _git_command.run(["update-index", "-q", "--refresh"], top, capture_output=True)


def _saved_tree(worktree: pathlib.Path, stash: str) -> str:
    """追跡済みと未追跡のファイルを合わせた、退避した時の作業ツリー全体のtreeを返す。  pyfltr: allow-comment"""
    if not _has(worktree, f"{stash}^3"):
        return _oid(worktree, "rev-parse", f"{stash}^{{tree}}")
    top = _top(worktree)
    with _scratch(worktree) as scratch:
        index = scratch / "index"
        _git(top, "read-tree", f"{stash}^{{tree}}", index=index)
        untracked = _git(top, "ls-tree", "-r", "-z", f"{stash}^3")
        _git(top, "update-index", "-z", "--index-info", index=index, data=untracked)
        return _oid(top, "write-tree", index=index)


def _changes(top: pathlib.Path, before: str, after: str) -> tuple[set[str], set[str]]:
    """2つのtreeで違うファイルを、`before`にあるものと`after`にあるものに分けて返す。submoduleの中身は扱わない。

    pyfltr: allow-comment
    """
    fields = _split(_git(top, "diff-tree", "-r", "-z", "--raw", "--no-renames", before, after))
    present: set[str] = set()
    wanted: set[str] = set()
    for header, path in zip(fields[::2], fields[1::2], strict=True):
        old, new = header.removeprefix(":").split(" ")[:2]
        if old == _GITLINK:
            continue
        if int(old, 8):
            present.add(path)
        if int(new, 8) and new != _GITLINK:
            wanted.add(path)
    return present, wanted


def _differing(top: pathlib.Path, tree: str, paths: set[str]) -> set[str]:
    """`tree`にある`paths`のうち、改行の変換などをした後の作業ツリーの内容が`tree`と違うものを返す。  pyfltr: allow-comment"""
    if not paths:
        return set()
    with _scratch(top) as scratch:
        index = scratch / "index"
        _git(top, "read-tree", tree, index=index)
        _git(top, "update-index", "-z", "--add", "--remove", "--stdin", index=index, data=_join(sorted(paths)))
        current = _oid(top, "write-tree", index=index)
    return set(_split(_git(top, "diff-tree", "-r", "-z", "--name-only", "--no-renames", tree, current)))


def _mark(path: pathlib.Path) -> _Mark:
    """変換前の内容を見分ける値を返す。ファイルかsymlinkがなければNoneを返す。  pyfltr: allow-comment"""
    try:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            return mode, str(path.readlink())
        return (mode, hashlib.sha256(path.read_bytes()).hexdigest()) if stat.S_ISREG(mode) else None
    except FileNotFoundError, NotADirectoryError:
        return None


def _replace(worktree: pathlib.Path, before: str, after: str) -> list[str]:
    """内容が`before`と同じファイルだけを`after`の内容にする。どちらとも違うため残したファイルを返す。

    先に印を取ってから`before`と比べ、書き換える直前に印を取り直すため、間のどこで編集されても書き換えない。
    pyfltr: allow-comment
    """
    top = _top(worktree)
    present, wanted = _changes(top, before, after)
    marks = {path: _mark(top / path) for path in present}
    skipped = _differing(top, before, present)
    with _scratch(worktree) as scratch:
        index, files = scratch / "index", scratch / "files"
        files.mkdir()
        _git(top, "read-tree", after, index=index)
        # 作業ツリーの`.gitattributes`でなく`after`のものに従わせるため、空の場所へ書き出す。  pyfltr: allow-comment
        _git(
            files,
            f"--git-dir={_oid(top, 'rev-parse', '--absolute-git-dir')}",
            "--work-tree=.",
            "checkout-index",
            "-z",
            "--stdin",
            index=index,
            data=_join(sorted(wanted - skipped)),
        )
        # ファイルとディレクトリが入れ替わる変更のため、消す方を先に行う。  pyfltr: allow-comment
        for path in sorted(present - wanted - skipped):
            if _mark(top / path) != marks[path]:
                skipped.add(path)
                continue
            (top / path).unlink(missing_ok=True)
            _prune(top / path, top, worktree)
        for path in sorted(wanted - skipped):
            if not _ready(top / path, marks.get(path)):
                skipped.add(path)
                continue
            _move(files / path, top / path)
    differing = _differing(top, after, skipped & wanted)
    return sorted(path for path in skipped if path in differing or (path not in wanted and _mark(top / path) is not None))


def _ready(path: pathlib.Path, mark: _Mark) -> bool:
    if mark is not None:
        return _mark(path) == mark
    if path.is_dir() and not path.is_symlink():
        with contextlib.suppress(OSError):
            path.rmdir()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except FileExistsError, NotADirectoryError:
        return False
    return not os.path.lexists(path)


def _prune(path: pathlib.Path, top: pathlib.Path, worktree: pathlib.Path) -> None:
    """空になった親を消す。呼び出し元がいるディレクトリは残す。  pyfltr: allow-comment"""
    for parent in path.parents:
        if parent == top or worktree.is_relative_to(parent):
            return
        try:
            parent.rmdir()
        except OSError:
            return


def _move(source: pathlib.Path, target: pathlib.Path) -> None:
    try:
        source.replace(target)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        target.unlink(missing_ok=True)
        shutil.move(source, target)
