"""更新の途中でほかの人やエージェントが加えた編集を、保存せずに消さないことの試験。  pyfltr: allow-comment"""

import pathlib
import signal
from collections.abc import Callable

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
    # Windowsの実機では、gitの起動が重く1件に4〜9秒かかる。  pyfltr: allow-comment
    pytest.mark.timeout(60),
]


def _write(path: pathlib.Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")


def _pair(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path]:
    """`other.txt`も追跡し、上流が`tracked.txt`を1件先へ進めた組を作る。  pyfltr: allow-comment"""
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


@pytest.mark.windows
@pytest.mark.parametrize("path", ["other.txt", "memo.txt"], ids=["tracked", "untracked"])
def test_edit_during_the_pull_stays_when_the_saved_changes_cannot_return(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    local, _seed = _pair(tmp_path, monkeypatch)
    _write(local / path, "更新前の変更\n")

    def edit() -> None:
        _write(local / path, "取得の間の編集\n")
        _write(local / "tracked.txt", "無関係な編集\n")

    _edit_after_pull(monkeypatch, edit)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    assert (local / path).read_text(encoding="utf-8") == "取得の間の編集\n"
    assert (local / "tracked.txt").read_text(encoding="utf-8") == "無関係な編集\n"
    assert "+更新前の変更" in _saved(local)
    reference = _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree")
    guidance = capsys.readouterr().err
    assert "作業ツリーをそのまま残しました" in guidance
    assert reference in guidance


def test_unrelated_edit_during_the_pull_and_the_saved_changes_both_return(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    local, _seed = _pair(tmp_path, monkeypatch)
    _write(local / "memo.txt", "更新前の変更\n")
    _edit_after_pull(monkeypatch, lambda: _write(local / "other.txt", "取得の間の編集\n"))

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0

    assert (local / "memo.txt").read_text(encoding="utf-8") == "更新前の変更\n"
    assert (local / "other.txt").read_text(encoding="utf-8") == "取得の間の編集\n"
    assert not _git(local, "for-each-ref", "refs/worktree", "refs/atk/worktree-stash")


@pytest.mark.parametrize("path", ["tracked.txt", "other.txt", "memo.txt"], ids=["conflicted", "tracked", "untracked"])
@pytest.mark.parametrize("dirty", [False, True])
def test_edit_during_a_conflicting_pull_is_saved_before_the_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], path: str, dirty: bool
) -> None:
    local, seed = _pair(tmp_path, monkeypatch)
    _write(local / "tracked.txt", "手元のcommit\n")
    _git(local, "commit", "-am", "local")
    if dirty:
        _write(local / "memo.txt", "更新前の変更\n")
    _edit_after_pull(monkeypatch, lambda: _write(local / path, "取得の間の編集\n"))

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0

    assert _git(local, "status", "--porcelain") == ""
    assert _git(local, "symbolic-ref", "--short", "HEAD") == "master"
    assert _git(local, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")
    assert "+取得の間の編集" in _saved(local)
    assert ("+更新前の変更" in _saved(local)) is dirty
    edits = [ref for ref in _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree").splitlines() if "edits" in ref]
    assert len(edits) == 1
    assert edits[0] in capsys.readouterr().err
    assert [failure.title for failure in update_dotfiles_runtime.continued_failures] == ["更新の間に加わった編集の復元"]


@pytest.mark.windows
@pytest.mark.parametrize("path", ["other.txt", "ignored.txt"], ids=["tracked", "ignored"])
def test_edit_after_the_last_save_stops_the_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    """保存した直後の編集は、Gitが上書きを拒み、作業ツリーに残る。  pyfltr: allow-comment"""
    local, seed = _pair(tmp_path, monkeypatch)
    _write(local / ".git" / "info" / "exclude", "ignored.txt\n")
    _write(local / "tracked.txt", "手元のcommit\n")
    _git(local, "commit", "-am", "local")
    change = update_dotfiles_process.run_git_change

    def edit_before_checkout(*arguments: str) -> bool:
        if arguments[0] == "checkout":
            _write(seed / path, "後から進んだ上流\n")
            _git(seed, "add", "--force", path)
            _git(seed, "commit", "-m", "later")
            _git(seed, "push")
            _git(local, "fetch", "--quiet")
            _write(local / path, "保存した後の編集\n")
        return change(*arguments)

    monkeypatch.setattr(update_dotfiles_process, "run_git_change", edit_before_checkout)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    assert (local / path).read_text(encoding="utf-8") == "保存した後の編集\n"
    guidance = capsys.readouterr().err
    assert "競合からの回復を中止しました" in guidance
    assert "git switch update-dotfiles-recovery-" in guidance


def test_edit_during_an_interrupted_conflicting_pull_is_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local, _seed = _pair(tmp_path, monkeypatch)
    _write(local / "tracked.txt", "手元のcommit\n")
    _git(local, "commit", "-am", "local")
    head = _git(local, "rev-parse", "HEAD")
    _write(local / "memo.txt", "更新前の変更\n")

    def edit() -> None:
        _write(local / "other.txt", "取得の間の編集\n")
        signal.raise_signal(signal.SIGINT)

    _edit_after_pull(monkeypatch, edit)

    with pytest.raises(KeyboardInterrupt):
        _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30)

    assert _git(local, "rev-parse", "HEAD") == head
    assert _git(local, "symbolic-ref", "--short", "HEAD") == "master"
    assert (local / "memo.txt").read_text(encoding="utf-8") == "更新前の変更\n"
    assert "+取得の間の編集" in _saved(local)
    assert _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree") in capsys.readouterr().err


@pytest.mark.parametrize("stopped", ["recorded", "shared"])
def test_save_stopped_after_clearing_the_worktree_returns_or_guides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], stopped: str
) -> None:
    """退避が作業ツリーを空にした後に時間切れで止まっても、変更を戻すか、戻すコマンドを示す。  pyfltr: allow-comment"""
    local, _seed = _pair(tmp_path, monkeypatch)
    _write(local / "other.txt", "更新前の変更\n")
    _write(local / "memo.txt", "未追跡\n")
    run_stash = update_dotfiles_stashing._run_worktree_stash

    def stop_after_save(*arguments: str) -> object:
        if arguments[0] != "save":
            return run_stash(*arguments)
        if stopped == "recorded":
            assert run_stash(*arguments) is not None
        else:
            assert update_dotfiles_process.run_git_change("stash", "push", "--include-untracked")
        return None

    monkeypatch.setattr(update_dotfiles_stashing, "_run_worktree_stash", stop_after_save)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    if stopped == "shared":
        command = f"git stash apply --index {_git(local, 'rev-parse', 'refs/stash')}"
        assert command in capsys.readouterr().err
        _git(local, *command.split()[1:])
    assert (local / "other.txt").read_text(encoding="utf-8") == "更新前の変更\n"
    assert (local / "memo.txt").read_text(encoding="utf-8") == "未追跡\n"
    assert not _git(local, "for-each-ref", "refs/worktree", "refs/atk/worktree-stash")
