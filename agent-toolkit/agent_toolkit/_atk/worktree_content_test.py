import collections
import contextvars
import os
import pathlib
import shutil
import typing

import pytest

from agent_toolkit._atk import worktree_content as content
from agent_toolkit._atk import worktree_stash as stash
from agent_toolkit._common import atomic_file
from agent_toolkit._git import command, stale_lock
from agent_toolkit._testing import git_repository

pytestmark = pytest.mark.windows

_REF = "refs/worktree/saved"
_KINDS = ("saved", "clean", "memo")
_EDITS = 30


def _git(repository: pathlib.Path, *arguments: str) -> str:
    return git_repository.git_output(repository, *arguments)


def _write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())


def _repository(path: pathlib.Path) -> pathlib.Path:
    return git_repository.init_repository(path, initial_branch="main", files={"kept.txt": "base\n"}, commit_message="基準")


def _files(top: pathlib.Path) -> dict[str, tuple[bool, bytes | str]]:
    result: dict[str, tuple[bool, bytes | str]] = {}
    for path in top.rglob("*"):
        relative = path.relative_to(top)
        if ".git" in relative.parts:
            continue
        if path.is_symlink():
            result[relative.as_posix()] = (False, str(path.readlink()))
        elif path.is_file():
            result[relative.as_posix()] = (os.access(path, os.X_OK), path.read_bytes())
    return result


def _state(top: pathlib.Path) -> tuple[object, str, str]:
    return _files(top), _git(top, "status", "--porcelain=v1", "--untracked-files=all"), _git(top, "write-tree")


def _edit_everything(top: pathlib.Path) -> None:
    _write(top / "edited.txt", "変更\n")
    _write(top / "both.txt", "stage\n")
    _git(top, "add", "both.txt")
    _write(top / "both.txt", "作業\n")
    (top / "deleted.txt").unlink()
    _git(top, "rm", "--quiet", "staged-deleted.txt")
    _write(top / "crlf.txt", "一\r\n二\r\n変更\r\n")
    _write(top / "auto.txt", "一\r\n変更\r\n")
    _write(top / ".gitattributes", "crlf.txt -text\n*.bin filter=none\n")
    _write(top / "added.txt", "追加\n")
    _git(top, "add", "added.txt")
    _write(top / "new" / "deep" / "日本語 [a].txt", "未追跡\n")
    _write(top / "ignored.log", "無視\n")
    _write(top / "logs" / "ignored.log", "無視\n")
    _write(top / "module" / "file.txt", "submoduleの編集\n")
    _git(top / "module", "commit", "--quiet", "--allow-empty", "-m", "次")
    if os.name != "nt":
        (top / "run.sh").chmod(0o755)
        (top / "link").unlink()
        (top / "link").symlink_to("both.txt")
        (top / "new-link").symlink_to("なし")


def _swap_files_and_directories(top: pathlib.Path) -> None:
    (top / "to-directory").unlink()
    _write(top / "to-directory" / "inner.txt", "中\n")
    shutil.rmtree(top / "to-file")
    _write(top / "to-file", "ファイル\n")


def _everything(tmp_path: pathlib.Path) -> pathlib.Path:
    top = tmp_path / "new"
    names = ("edited", "both", "deleted", "staged-deleted", "crlf", "auto")
    files = {f"{name}.txt": "一\n二\n" for name in names}
    files |= {".gitattributes": "crlf.txt text eol=crlf\nauto.txt text=auto\n", ".gitignore": "*.log\n"}
    files |= {"to-directory": "x\n", "to-file/inner.txt": "y\n", "run.sh": "z\n"}
    git_repository.init_repository(top, initial_branch="main", files=files, commit_message="基準")
    if os.name != "nt":
        (top / "link").symlink_to("edited.txt")
    git_repository.init_repository(top / "module", initial_branch="main", files={"file.txt": "a\n"}, commit_message="中")
    _git(top, "add", "--all")
    _git(top, "commit", "--quiet", "-m", "submodule")
    _edit_everything(top)
    return top


@pytest.mark.parametrize("swapped", [False, True])
def test_save_and_restore_match_git_stash(tmp_path: pathlib.Path, swapped: bool) -> None:
    top = _everything(tmp_path)
    if swapped:
        _swap_files_and_directories(top)
    reference = tmp_path / "reference"
    shutil.copytree(top, reference, symlinks=True)
    before = _state(top)

    assert stash.save("saved", cwd=top) == 0
    _git(reference, "stash", "push", "--quiet", "--include-untracked")

    for part in ("^{tree}", "^1", "^2^{tree}", "^3^{tree}"):
        assert _git(top, "rev-parse", _REF + part) == _git(reference, "rev-parse", "refs/stash" + part)
    assert _state(top) == _state(reference)
    if swapped:
        return  # ファイルをディレクトリに替えた変更は、`git stash apply`が途中で拒む。 pyfltr: allow-comment(外部制約)
    for repository, saved in ((top, _REF), (reference, "refs/stash")):
        _git(repository, "stash", "apply", "--index", saved)
    assert _state(top) == _state(reference) == before


@pytest.mark.parametrize("prepared", ["tracked", "untracked", "directory", "uncached"])
def test_save_of_one_kind_matches_git_stash(tmp_path: pathlib.Path, prepared: str) -> None:
    top = _repository(tmp_path / "new")
    if prepared == "tracked":
        _write(top / "kept.txt", "変更\n")
    elif prepared == "uncached":
        _git(top, "rm", "--quiet", "--cached", "kept.txt")
        _write(top / "kept.txt", "変更\n")
    else:
        _write(top / "sub" / "memo.txt", "未追跡\n")
    reference = tmp_path / "reference"
    shutil.copytree(top, reference)

    assert stash.save("saved", cwd=top / "sub" if prepared == "directory" else top) == 0
    _git(reference, "stash", "push", "--quiet", "--include-untracked")

    assert _git(top, "rev-list", "--count", "--no-walk", f"{_REF}^@") == ("2" if prepared == "tracked" else "3")
    assert _git(top, "rev-parse", f"{_REF}^{{tree}}") == _git(reference, "rev-parse", "stash^{tree}")
    assert _state(top) == _state(reference)
    assert (top / "sub").exists() is (prepared == "directory")


def _edit_while_git_writes(top: pathlib.Path, log: pathlib.Path) -> pathlib.Path:
    hook = top / ".git" / "hooks" / "post-index-change"
    commands = "\n".join(f'printf "{kind}-$n-late\\n" > "$top/{kind}-$n.txt"' for kind in (*_KINDS, "fresh"))
    _write(
        hook,
        f'#!/bin/sh\ntop="{top.as_posix()}"\necho x >> "{log.as_posix()}"\nn=$(wc -l < "{log.as_posix()}" | tr -d " ")\n'
        f"{commands}\n",
    )
    hook.chmod(0o755)
    return hook


def test_edits_during_the_save_stay_in_the_worktree_or_the_stash(tmp_path: pathlib.Path) -> None:
    tracked = {f"{kind}-{number}.txt": "base\n" for kind in ("saved", "clean") for number in range(1, _EDITS + 1)}
    top = git_repository.init_repository(tmp_path / "new", initial_branch="main", files=tracked, commit_message="基準")
    for number in range(1, _EDITS + 1):
        _write(top / f"saved-{number}.txt", "更新前の変更\n")
        _write(top / f"memo-{number}.txt", "更新前の未追跡\n")
    log = tmp_path / "log"
    hook = _edit_while_git_writes(top, log)

    assert stash.save("saved", cwd=top) == 0

    hook.unlink()
    count = len(log.read_text(encoding="utf-8").splitlines())
    assert 2 < count <= _EDITS
    saved = set(_git(top, "grep", "-h", "late", f"{_REF}^{{tree}}", f"{_REF}^3").splitlines())
    left = {line for path in top.glob("*.txt") for line in path.read_text(encoding="utf-8").splitlines()}
    written = {f"{kind}-{number}-late" for kind in (*_KINDS, "fresh") for number in range(1, count + 1)}
    assert written <= saved | left
    assert _git(top, "show", f"{_REF}:saved-{_EDITS}.txt") == "更新前の変更"
    assert (top / f"saved-{_EDITS}.txt").read_text(encoding="utf-8") == "base\n"
    assert not (top / f"memo-{_EDITS}.txt").exists()


def test_edit_just_before_a_file_is_replaced_stays(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    top = _repository(tmp_path / "new")
    _write(top / "kept.txt", "変更\n")
    _write(top / "memo.txt", "未追跡\n")
    git = content._git

    def edit_after_checkout(cwd: pathlib.Path, *arguments: str, **options: object) -> bytes:
        output = git(cwd, *arguments, **options)  # ty: ignore[invalid-argument-type]
        if "checkout-index" in arguments:
            _write(top / "kept.txt", "直前の編集\n")
            _write(top / "memo.txt", "直前の未追跡\n")
        return output

    monkeypatch.setattr(content, "_git", edit_after_checkout)

    assert stash.save("saved", cwd=top) == 0

    assert (top / "kept.txt").read_text(encoding="utf-8") == "直前の編集\n"
    assert (top / "memo.txt").read_text(encoding="utf-8") == "直前の未追跡\n"
    assert _git(top, "show", f"{_REF}:kept.txt") == "変更"
    output = capsys.readouterr()
    assert "kept.txt、memo.txt" in output.err
    assert output.out.splitlines()[-1] == _REF


def _stop_clearing(monkeypatch: pytest.MonkeyPatch, stopped: str, error: BaseException) -> None:
    git, move = content._git, content._move
    calls: collections.Counter[str] = collections.Counter()

    def stop_git(cwd: pathlib.Path, *arguments: str, **options: object) -> bytes:
        calls[arguments[0]] += 1
        if arguments[0] == "reset" and stopped == "before-index":
            raise error
        output = git(cwd, *arguments, **options)  # ty: ignore[invalid-argument-type]
        if arguments[0] == "reset" and stopped == "after-index":
            raise error
        return output

    def stop_move(source: pathlib.Path, target: pathlib.Path) -> None:
        calls["move"] += 1
        if stopped == "between-files" and calls["move"] == 3:
            raise error
        move(source, target)

    monkeypatch.setattr(content, "_git", stop_git)
    monkeypatch.setattr(content, "_move", stop_move)


@pytest.mark.parametrize("stopped", ["between-files", "before-index", "after-index"])
@pytest.mark.parametrize("killed", [False, True])
def test_stopped_save_returns_everything(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stopped: str,
    killed: bool,
) -> None:
    top = _everything(tmp_path)
    _swap_files_and_directories(top)
    before = _state(top)
    with monkeypatch.context() as patcher:
        _stop_clearing(patcher, stopped, KeyboardInterrupt() if killed else OSError("止めた"))
        if killed:
            patcher.setattr(stash, "_return_cleared", lambda *_arguments: False)
            with pytest.raises(KeyboardInterrupt):
                stash.save("saved", cwd=top)
        else:
            assert stash.save("saved", cwd=top) == 1
    if killed:
        assert _state(top) != before
        assert _git(top, "rev-parse", "--verify", _REF)
        assert not content.put_back(top, _REF)
        assert stash.drop(_REF, cwd=top) == 0
    else:
        assert "変更は作業ツリーに戻した" in capsys.readouterr().err

    assert _state(top) == before
    assert not _git(top, "for-each-ref", "refs/worktree", "refs/atk/worktree-stash", "refs/stash")
    assert not list((top / ".git").glob("worktree-stash-*"))


def test_stopped_save_with_a_later_edit_shows_commands_that_restore_both(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    top = _repository(tmp_path / "new")
    _write(top / "kept.txt", "変更\n")
    _write(top / "memo.txt", "未追跡\n")
    git = content._git

    def stop(cwd: pathlib.Path, *arguments: str, **options: object) -> bytes:
        if arguments[0] == "reset":
            _write(top / "kept.txt", "後の編集\n")
            raise OSError("止めた")
        return git(cwd, *arguments, **options)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(content, "_git", stop)
    assert stash.save("saved", cwd=top) == 1
    monkeypatch.setattr(content, "_git", git)

    assert (top / "kept.txt").read_text(encoding="utf-8") == "後の編集\n"
    guidance = capsys.readouterr().err
    assert "atk worktree-stash save --label=" in guidance
    assert f"git stash apply --index {_REF}" in guidance
    assert stash.save("left", cwd=top) == 0
    _git(top, "stash", "apply", "--index", _REF)
    assert (top / "kept.txt").read_text(encoding="utf-8") == "変更\n"
    assert (top / "memo.txt").read_text(encoding="utf-8") == "未追跡\n"
    assert _git(top, "show", "refs/worktree/left:kept.txt") == "後の編集"


def test_save_works_without_an_identity(tmp_path: pathlib.Path) -> None:
    top = _repository(tmp_path / "new")
    _git(top, "config", "user.useConfigOnly", "true")
    for name in ("user.name", "user.email"):
        git_repository.run_git(top, "config", "--unset-all", name, check=False)
    _write(top / "memo.txt", "未追跡\n")

    assert stash.save("saved", cwd=top) == 0
    assert _git(top, "show", f"{_REF}^3:memo.txt") == "未追跡"


@pytest.mark.parametrize("fail", [False, True])
def test_save_preserves_a_later_stage_and_edit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    top = _repository(tmp_path / "new")
    _write(top / "kept.txt", "saved")
    _write(top / "other", "staged")
    _git(top, "add", "other")
    clear = content.clear

    def stage(worktree: pathlib.Path, oid: str) -> list[str]:
        _write(top / "kept.txt", "second")
        _git(top, "add", "kept.txt")
        _write(top / "kept.txt", "third")
        if fail:
            _write(top / "other", "later")
            _git(top, "add", "other")
            raise OSError("止めた")
        return clear(worktree, oid)

    monkeypatch.setattr(content, "clear", stage)
    assert stash.save("saved", cwd=top) == int(fail)
    assert _git(top, "show", ":kept.txt") == "second"
    assert (top / "kept.txt").read_bytes() == b"third"
    assert _git(top, "show", f"{_REF}:kept.txt") == "saved"
    assert _git(top, "show", f"{_REF}^2:other") == "staged"
    if fail:
        assert _git(top, "show", ":other") == "later"
    else:
        assert not _git(top, "ls-files", "other")


def test_shared_drop_preserves_a_later_stash(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    top = _repository(tmp_path / "new")
    _write(top / "kept.txt", "first")
    _git(top, "stash", "push")
    output = stash._git_output

    def push(args: list[str], cwd: pathlib.Path) -> str | None:
        oid = output(args, cwd)
        if args == ["rev-parse", "--verify", "stash@{0}"]:
            _write(top / "kept.txt", "later")
            _git(top, "stash", "push")
        return oid

    with monkeypatch.context() as patch:
        patch.setattr(stash, "_git_output", push)
        result = stash.drop("stash@{0}", cwd=top)
    assert _git(top, "show", "stash@{0}:kept.txt") == "later"
    assert result == 1
    assert _git(top, "show", "stash@{1}:kept.txt") == "first"
    assert stash.drop("stash@{1}", cwd=top) == 0
    assert len(_git(top, "stash", "list").splitlines()) == 1
    _git(top, "stash", "apply")
    assert (top / "kept.txt").read_bytes() == b"later"


@pytest.mark.parametrize("backend", ["files", "reftable"])
def test_shared_drop_keeps_other_refs_and_older_entries(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", backend)
    top = _repository(tmp_path / "new")
    assert _git(top, "rev-parse", "--show-ref-format") == backend
    original = _git(top, "rev-parse", "HEAD")
    for name in ("first", "second"):
        _write(top / "kept.txt", name)
        _git(top, "stash", "push")
    _git(top, "pack-refs", "--all")
    assert stash.drop("stash@{0}", cwd=top) == 0
    assert _git(top, "show", "stash@{0}:kept.txt") == "first"
    _git(top, "pack-refs", "--all")
    assert stash.drop("stash@{0}", cwd=top) == 0
    assert not _git(top, "stash", "list")
    assert _git(top, "rev-parse", "HEAD") == original


def test_save_stops_if_the_recorded_stage_was_committed(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    top = _repository(tmp_path / "new")
    _write(top / "kept.txt", "saved")
    _git(top, "add", "kept.txt")
    clear = content.clear

    def commit(worktree: pathlib.Path, oid: str) -> list[str]:
        _git(top, "commit", "-m", "saved")
        return clear(worktree, oid)

    monkeypatch.setattr(content, "clear", commit)
    assert stash.save("saved", cwd=top) == 1
    assert _git(top, "status", "--porcelain") == ""
    assert _git(top, "show", "HEAD:kept.txt") == "saved"


@pytest.mark.parametrize("fail", [False, True])
def test_later_gitlink_survives_ignored_submodule_diff(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    top = _repository(tmp_path / "new")
    _git(top, "update-index", "--add", "--cacheinfo", "160000", _git(top, "rev-parse", "HEAD"), "sub")
    _git(top, "commit", "-m", "link")
    later = _git(top, "rev-parse", "HEAD")
    _git(top, "config", "diff.ignoreSubmodules", "all")
    _write(top / "kept.txt", "saved")
    _git(top, "add", "kept.txt")
    clear = content.clear

    def stage(worktree: pathlib.Path, oid: str) -> list[str]:
        _git(top, "update-index", "--cacheinfo", "160000", later, "sub")
        if fail:
            raise OSError("中断")
        return clear(worktree, oid)

    monkeypatch.setattr(content, "clear", stage)
    assert stash.save("saved", cwd=top) == int(fail)
    assert _git(top, "rev-parse", ":sub") == later
    assert _git(top, "show", ":kept.txt") == ("saved" if fail else "base")


@pytest.mark.parametrize("target", ["refs/stash", "logs/refs/stash"])
def test_shared_drop_keeps_the_list_on_ref_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    top = _repository(tmp_path / "new")
    for name in ("first", "second"):
        _write(top / "kept.txt", name)
        _git(top, "stash", "push")
    before = _git(top, "stash", "list", "--format=%H")
    replace = atomic_file.replace_file

    def fail(source: pathlib.Path, destination: pathlib.Path) -> None:
        if destination == top / ".git" / target:
            raise OSError("中断")
        replace(source, destination)

    monkeypatch.setattr(atomic_file, "replace_file", fail)
    assert stash.drop("stash@{0}", cwd=top) == 1
    assert _git(top, "stash", "list", "--format=%H") == before
    assert _git(top, "show", "refs/stash:kept.txt") == "second"


@pytest.mark.parametrize("operation", ["clear", "restore", "files", "reftable"])
def test_stale_recovery_respects_the_stash_operation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    dropping = operation in {"files", "reftable"}
    if dropping:
        monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", operation)
    top = _repository(tmp_path / "new")
    other = tmp_path / "other"
    _git(top, "worktree", "add", "--detach", str(other))
    _write(top / "kept.txt", "saved")
    if dropping:
        _git(top, "stash", "push")
        _write(top / "kept.txt", "later")
        change = ["stash", "store", "-m", "later", _git(top, "stash", "create")]
    else:
        change = ["add", "kept.txt"]
    context = stale_lock.LockContext(lambda: False, stale_lock.ProcessScan, stale_lock.ProcessScan)
    monkeypatch.setattr(stale_lock, "command_context", lambda *_: context)
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(stale_lock, "DEFAULT_WAIT_SECONDS", 0.15)
    run = command.run
    attempted = False

    def interrupt(args: list[str], *positional: typing.Any, **options: typing.Any) -> object:
        nonlocal attempted
        if operation == "restore" and args[0] == "reset":
            raise OSError("中断")
        if not attempted and (
            args[:2] == ["stash", "drop"]
            if dropping
            else args[0] == ("update-index" if operation == "restore" else "reset") and not options.get("env")
        ):
            attempted = True
            if not dropping:
                _write(top / "kept.txt", "later")
            result = contextvars.Context().run(run, change, other if dropping else top, capture_output=True)
            assert result.returncode != 0, "所有中のロックが回収された"
        return run(args, *positional, **options)

    monkeypatch.setattr(command, "run", interrupt)
    if dropping:
        assert stash.drop("stash@{0}", cwd=top) == 0
        assert not _git(top, "stash", "list")
    else:
        assert stash.save("saved", cwd=top) == int(operation == "restore")
        assert _git(top, "show", ":kept.txt") == "base"
    assert attempted
