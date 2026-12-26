import pathlib
import re
import shlex
import subprocess
from collections.abc import Callable
from typing import Any

import pytest
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles_process  # noqa: E402
    import update_dotfiles_runtime  # noqa: E402
    import update_dotfiles_stashing  # noqa: E402
    from update_dotfiles_test_helpers import (  # noqa: E402
        _REAL_UPDATE_GIT_WITH_RECOVERY,
        _create_git_pair,
        _git,
        _patch_real_pull,
    )
    from update_dotfiles_test_helpers import _own_git_process_scan as _own_git_process_scan  # noqa: E402
    from update_dotfiles_test_helpers import _real_stash_runtime as _real_stash_runtime  # noqa: E402
    from update_dotfiles_test_helpers import _separate_git_recovery as _separate_git_recovery  # noqa: E402

pytestmark = [
    pytest.mark.usefixtures("own_process_tree", "real_stash_runtime"),
    # Windowsの実機では、gitの起動が重く1件に4〜9秒かかる。 pyfltr: allow-comment(外部制約)
    pytest.mark.timeout(60),
]


def _write(path: pathlib.Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")


def _pair(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path]:
    local, seed, _remote = _create_git_pair(tmp_path)
    _write(seed / "other.txt", "other\n")
    _git(seed, "add", "other.txt")
    _git(seed, "commit", "-m", "other")
    _git(seed, "push")
    _git(local, "pull", "--quiet")
    _write(seed / "tracked.txt", "upstream\n")
    _git(seed, "commit", "-am", "upstream")
    _git(seed, "push")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    _patch_real_pull(monkeypatch, local)
    return local, seed


def _edit_after_pull(monkeypatch: pytest.MonkeyPatch, edit: Callable[[], None]) -> None:
    pull = update_dotfiles_process.run_git_pull

    def edited_pull(step_no: int, total: int, *, timeout: float | None) -> int:
        code = pull(step_no, total, timeout=timeout)
        edit()
        return code

    monkeypatch.setattr(
        update_dotfiles_process,
        "run_git_pull",
        lambda step, total, *, timeout, **_kwargs: edited_pull(step, total, timeout=timeout),
    )


def _saved(local: pathlib.Path) -> str:
    refs = _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree").splitlines()
    return "\n".join(_git(local, "stash", "show", "-p", "--include-untracked", ref) for ref in refs)


def _left(local: pathlib.Path) -> str:
    return _git(local, "for-each-ref", "refs/worktree", "refs/atk/worktree-stash", "refs/stash", "refs/heads/update-dotfiles-*")


@pytest.mark.windows
@pytest.mark.parametrize("path", ["other.txt", "memo.txt"], ids=["tracked", "untracked"])
@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.parametrize("local_commit", ["none", "clean", "conflicting"])
def test_unrelated_edit_during_the_pull_stays_in_the_worktree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, path: str, dirty: bool, local_commit: str
) -> None:
    local, seed = _pair(tmp_path, monkeypatch)
    if local_commit != "none":
        _write(local / ("tracked.txt" if local_commit == "conflicting" else "committed.txt"), "手元のコミット\n")
        _git(local, "add", ".")
        _git(local, "commit", "-m", "local")
    head = _git(local, "rev-parse", "HEAD")
    _write(local / "staged.txt", "stage済み\n")
    _git(local, "add", "staged.txt")
    if dirty:
        _write(local / path, "更新前の変更\n")
    _edit_after_pull(monkeypatch, lambda: _write(local / path, "取得の間の編集\n"))

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0

    assert (local / path).read_text(encoding="utf-8") == "取得の間の編集\n"
    assert (local / "tracked.txt").read_text(encoding="utf-8") == "upstream\n"
    entries = ["M other.txt", "A  staged.txt"] if path == "other.txt" else ["A  staged.txt", "?? memo.txt"]
    assert _git(local, "status", "--porcelain").splitlines() == entries
    assert _git(local, "diff", "--cached", "--name-only") == "staged.txt"
    assert _git(local, "symbolic-ref", "--short", "HEAD") == "master"
    base = "HEAD^" if local_commit == "clean" else "HEAD"
    assert _git(local, "rev-parse", base) == _git(seed, "rev-parse", "HEAD")
    if local_commit == "conflicting":
        assert _left(local).startswith(f"{head} commit\trefs/heads/update-dotfiles-recovery-")
        assert "\n" not in _left(local)
    else:
        assert not _left(local)


@pytest.mark.windows
@pytest.mark.parametrize("dirty", [False, True])
def test_conflicting_edit_during_the_pull_is_kept_in_the_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], dirty: bool
) -> None:
    local, seed = _pair(tmp_path, monkeypatch)
    if dirty:
        _write(local / "memo.txt", "更新前の変更\n")
    _edit_after_pull(monkeypatch, lambda: _write(local / "tracked.txt", "取得の間の編集\n"))

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0

    assert _git(local, "status", "--porcelain") == ""
    assert _git(local, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")
    assert "+取得の間の編集" in _saved(local)
    assert ("+更新前の変更" in _saved(local)) is dirty
    guidance = capsys.readouterr().err
    copied = _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree")
    assert "全部を作業ツリーから外し" in guidance
    onto_new, *back = re.findall(r"`(git [^`]+)`", guidance)
    assert copied in onto_new
    applied = subprocess.run(shlex.split(onto_new), cwd=local, check=False, capture_output=True)  # noqa: S603
    assert applied.returncode == 1
    assert "<<<<<<<" in (local / "tracked.txt").read_text(encoding="utf-8")
    _git(local, "reset", "--quiet", "--hard")
    _git(local, "clean", "--quiet", "-fd")
    for command in back:
        _git(local, *shlex.split(command)[1:])
    assert (local / "tracked.txt").read_text(encoding="utf-8") == "取得の間の編集\n"


@pytest.mark.parametrize("changed", ["combined", "conflicted"])
@pytest.mark.parametrize("moment", ["after-copy", "before-write"])
def test_edit_just_before_the_move_stays_in_the_worktree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], changed: str, moment: str
) -> None:
    local, seed = _pair(tmp_path, monkeypatch)
    if changed == "combined":
        _write(seed / "tracked.txt", "1\n2\n3\n4\n5\n")
        _git(seed, "commit", "-am", "lines")
        _git(seed, "push")
        _git(local, "pull", "--quiet")
        _write(seed / "tracked.txt", "一\n2\n3\n4\n5\n")
        _git(seed, "commit", "-am", "later")
        _git(seed, "push")
    head = _git(local, "rev-parse", "HEAD")
    _write(local / "tracked.txt", "1\n2\n3\n4\n五\n")
    copy, change = update_dotfiles_stashing.copy_worktree, update_dotfiles_process.run_git_change

    def edited_copy(label: str) -> tuple[str, str] | None:
        copied = copy(label)
        if moment == "after-copy":
            _write(local / "tracked.txt", "直前の編集\n")
        return copied

    def edited_change(*arguments: str, **options: Any) -> bool:
        if moment == "before-write" and arguments[:3] == ("read-tree", "-m", "-u") and "--dry-run" not in arguments:
            _write(local / "tracked.txt", "直前の編集\n")
        return change(*arguments, **options)

    monkeypatch.setattr(update_dotfiles_stashing, "copy_worktree", edited_copy)
    monkeypatch.setattr(update_dotfiles_process, "run_git_change", edited_change)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    assert (local / "tracked.txt").read_text(encoding="utf-8") == "直前の編集\n"
    assert _git(local, "status", "--porcelain") == "M tracked.txt"
    assert _git(local, "rev-parse", "HEAD") == head
    guidance = capsys.readouterr().err
    assert "update-dotfilesを再実行してください" in guidance
    if moment == "after-copy":
        assert not _left(local)
    else:
        assert "+五" in _saved(local)


@pytest.mark.windows
@pytest.mark.parametrize("changed", ["behind", "local-commit", "combined", "conflict", "dirty-conflict", "published"])
def test_ignored_file_is_not_overwritten_by_an_added_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], changed: str
) -> None:
    local, seed = _pair(tmp_path, monkeypatch)
    if changed == "combined":
        _write(seed / "tracked.txt", "1\n2\n3\n4\n5\n")
        _git(seed, "commit", "-am", "lines")
        _git(seed, "push")
        _git(local, "pull", "--quiet")
        _write(seed / "tracked.txt", "一\n2\n3\n4\n5\n")
        _write(local / "tracked.txt", "1\n2\n3\n4\n五\n")
    _write(seed / "ignored.txt", "上流\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "ignored")
    _git(seed, "push")
    _write(local / ".git" / "info" / "exclude", "ignored.txt\n")
    _write(local / "ignored.txt", "手元\n")
    if changed == "local-commit":
        _write(local / "other.txt", "手元のコミット\n")
    if "conflict" in changed:
        _write(local / "tracked.txt", "手元のコミット\n")
    if changed not in {"behind", "combined", "published"}:
        _git(local, "commit", "-am", "local")
    if changed == "dirty-conflict":
        _write(local / "memo.txt", "更新前の変更\n")
    published = _git(seed, "rev-parse", "HEAD") if changed == "published" else None
    if published:
        _git(local, "fetch", "--quiet")
    before = _git(local, "rev-parse", "HEAD"), _git(local, "status", "--porcelain")
    tracked = (local / "tracked.txt").read_text(encoding="utf-8")

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30, published_head=published) == 1

    assert (local / "ignored.txt").read_text(encoding="utf-8") == "手元\n"
    assert (local / "tracked.txt").read_text(encoding="utf-8") == tracked
    assert (_git(local, "rev-parse", "HEAD"), _git(local, "status", "--porcelain")) == before
    assert not _left(local)
    assert "無視対象のファイル（ignored.txt）" in capsys.readouterr().err

    (local / "ignored.txt").rename(tmp_path / "moved.txt")
    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30, published_head=published) == 0
    assert (local / "ignored.txt").read_text(encoding="utf-8") == "上流\n"
    assert _git(local, "merge-base", "HEAD", "@{upstream}") == _git(seed, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("added", "kept"), [("cache/new.txt", "cache"), ("cache", "cache/kept.txt")], ids=["file-to-directory", "directory-to-file"]
)
def test_ignored_file_is_kept_when_a_directory_and_a_file_have_the_same_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], added: str, kept: str
) -> None:
    local, seed = _pair(tmp_path, monkeypatch)
    for root, name, content in ((seed, added, "上流\n"), (local, kept, "手元\n")):
        (root / name).parent.mkdir(exist_ok=True)
        _write(root / name, content)
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "cache")
    _git(seed, "push")
    _write(local / ".git" / "info" / "exclude", "cache\n")

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    assert (local / kept).read_text(encoding="utf-8") == "手元\n"
    assert f"無視対象のファイル（{kept}）" in capsys.readouterr().err


def test_ignored_file_with_the_same_content_does_not_stop_the_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    local, seed = _pair(tmp_path, monkeypatch)
    _write(seed / "ignored.txt", "同じ内容\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "ignored")
    _git(seed, "push")
    _write(local / ".git" / "info" / "exclude", "ignored.txt\n")
    _write(local / "ignored.txt", "同じ内容\n")

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0

    assert _git(local, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")
    assert _git(local, "status", "--porcelain") == ""


@pytest.mark.parametrize("failed", ["copy", "branch"])
def test_failure_before_the_move_changes_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, failed: str) -> None:
    local, _seed = _pair(tmp_path, monkeypatch)
    _write(local / "tracked.txt", "更新前の変更\n")
    _write(local / "memo.txt", "未追跡\n")
    before = _git(local, "rev-parse", "HEAD"), _git(local, "status", "--porcelain")
    if failed == "copy":
        monkeypatch.setattr(update_dotfiles_stashing, "copy_worktree", lambda _label: None)
    else:
        change = update_dotfiles_process.run_git_change
        monkeypatch.setattr(
            update_dotfiles_process,
            "run_git_change",
            lambda *words, **options: words[0] != "branch" and change(*words, **options),
        )

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    assert (_git(local, "rev-parse", "HEAD"), _git(local, "status", "--porcelain")) == before
    assert (local / "tracked.txt").read_text(encoding="utf-8") == "更新前の変更\n"


@pytest.mark.parametrize("path", ["tracked.txt", "other.txt"], ids=["conflicted", "unrelated"])
def test_edits_on_every_index_write_are_kept(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, path: str) -> None:
    local, _seed = _pair(tmp_path, monkeypatch)
    _write(local / "tracked.txt", "更新前の変更\n")
    log = tmp_path / "log"
    hook = local / ".git" / "hooks" / "post-index-change"

    def install() -> None:
        _write(
            hook,
            f'#!/bin/sh\necho x >> "{log.as_posix()}"\nn=$(wc -l < "{log.as_posix()}" | tr -d " ")\n'
            f'echo "fresh-$n" > "{local.as_posix()}/fresh-$n.txt"\necho "edit-$n" >> "{local.as_posix()}/{path}"\n',
        )
        hook.chmod(0o755)

    _edit_after_pull(monkeypatch, install)

    _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30)

    hook.unlink()
    count = len(log.read_text(encoding="utf-8").splitlines())
    assert count > 2
    kept = "\n".join((_saved(local), *(file.read_text(encoding="utf-8") for file in local.glob("*.txt"))))
    lines = {line.removeprefix("+") for line in kept.splitlines()}
    assert {f"{kind}-{number}" for kind in ("fresh", "edit") for number in range(1, count + 1)} <= lines
