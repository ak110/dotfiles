"""未コミットの内容をコミットへ写し、写した時と同じ内容のファイルだけを書き換える。

`git stash push`は、内容を保存した後に作業ツリー全体を片付けるため、その間に加わった編集と新しいファイルを消す。
ここでは写す処理と片付ける処理を分け、片付けはファイルごとに、直前の内容が写した内容と同じ時だけ行う。
同じ処理を逆向きに使い、途中で止まった片付けを元へ戻す。 pyfltr: allow-comment(判断の理由)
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
from agent_toolkit._git import stale_lock

_GITLINK = "160000"
_IDENTITY = ("-c", "user.name=git stash", "-c", "user.email=git@stash")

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
    """一時のインデックスと、置き換えるファイルを作る場所。置き換えを1操作で終えるため、`.git`の中に作る。
    pyfltr: allow-comment(判断の理由)
    """
    git_dir = _oid(worktree, "rev-parse", "--absolute-git-dir")
    path = _private_directory.make_temporary(git_dir, "worktree-stash-")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _join(paths: Iterable[str]) -> bytes:
    return b"".join(os.fsencode(path) + b"\0" for path in paths)


def _split(output: bytes) -> list[str]:
    return [os.fsdecode(path) for path in output.split(b"\0") if path]


def record(worktree: pathlib.Path, message: str) -> str | None:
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


@contextlib.contextmanager
def locked_index(worktree: pathlib.Path) -> Generator[None]:
    index = pathlib.Path(_oid(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    lock = index.with_name(index.name + ".lock")
    with stale_lock.protect(index.parent, lock), _scratch(worktree) as scratch:
        temporary = scratch / "index"
        if index.exists():
            shutil.copy2(index, temporary)
        with _git_environment.index_scope(temporary):
            yield
        if temporary.exists():
            temporary.replace(index)


def _check_head(top: pathlib.Path, stash: str) -> None:
    if _oid(top, "rev-parse", "HEAD") != _oid(top, "rev-parse", f"{stash}^1"):
        raise OSError("退避の記録後にHEADが変わった")


def _index_changes(top: pathlib.Path, revision: str) -> set[str]:
    args = ("diff", "--cached", "--ignore-submodules=none", "--no-renames", "--name-only", "-z")
    return set(_split(_git(top, *args, revision, "--")))


def clear(worktree: pathlib.Path, stash: str) -> list[str]:
    top = _top(worktree)
    base, saved = _oid(top, "rev-parse", f"{stash}^1^{{tree}}"), saved_tree(top, stash)
    with locked_index(top):
        _check_head(top, stash)
        left = _replace(worktree, saved, base)
        later = _index_changes(top, f"{stash}^2")
        if later:
            before = _oid(top, "write-tree")
            data = _join(f":(exclude,literal){path}" for path in later)
            _git(top, "reset", "--quiet", "--pathspec-from-file=-", "--pathspec-file-nul", base, data=data)
            if later.intersection(_index_changes(top, before)):
                raise OSError("後からステージした内容と退避したパスが競合した")
        else:
            _git(top, "reset", "--quiet", base, "--", ".")
        _refresh(top, base, saved, later)
    return sorted(later.union(left))


def put_back(worktree: pathlib.Path, stash: str) -> list[str]:
    top = _top(worktree)
    base, saved = _oid(top, "rev-parse", f"{stash}^1^{{tree}}"), saved_tree(top, stash)
    with locked_index(top):
        _check_head(top, stash)
        left = _replace(worktree, base, saved)
        later = _index_changes(top, f"{stash}^2")
        _refresh(top, base, saved, later)
    return sorted(later.union(left))


def _refresh(top: pathlib.Path, before: str, after: str, later: set[str]) -> None:
    """書き換えたファイルについて、インデックスが持つ古い大きさを捨てて調べ直す。

    Gitは大きさだけで変更ありと決めることがあり、改行の変換で大きさが変わったファイルを変更ありと示す。
    pyfltr: allow-comment(外部制約)
    """
    changed = set().union(*_changes(top, before, after)) - later
    entries = [entry for entry in _split(_git(top, "ls-files", "--stage", "-z")) if entry.partition("\t")[2] in changed]
    _git(top, "update-index", "-z", "--index-info", data=_join(entries))
    _git_command.run(["update-index", "-q", "--refresh"], top, capture_output=True)


def saved_tree(worktree: pathlib.Path, stash: str) -> str:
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
    if not paths:
        return set()
    with _scratch(top) as scratch:
        index = scratch / "index"
        _git(top, "read-tree", tree, index=index)
        _git(top, "update-index", "-z", "--add", "--remove", "--stdin", index=index, data=_join(sorted(paths)))
        current = _oid(top, "write-tree", index=index)
    return set(_split(_git(top, "diff-tree", "-r", "-z", "--name-only", "--no-renames", tree, current)))


def _mark(path: pathlib.Path) -> _Mark:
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
    pyfltr: allow-comment(判断の理由)
    """
    top = _top(worktree)
    present, wanted = _changes(top, before, after)
    marks = {path: _mark(top / path) for path in present}
    skipped = _differing(top, before, present)
    with _scratch(worktree) as scratch:
        index, files = scratch / "index", scratch / "files"
        files.mkdir()
        _git(top, "read-tree", after, index=index)
        # 作業ツリーの`.gitattributes`でなく`after`のものに従わせるため、空の場所へ書き出す。
        # pyfltr: allow-comment(判断の理由)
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
