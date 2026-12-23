"""更新の途中でほかの人やエージェントが加えた編集を、保存せずに消さないことの試験。  pyfltr: allow-comment"""

import pathlib
import re
import shlex
import signal
from collections.abc import Callable

import pytest
from agent_toolkit._atk import worktree_content, worktree_stash
from agent_toolkit._git import environment as git_environment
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


def _stop_save(monkeypatch: pytest.MonkeyPatch, label_suffix: str, stopped: str, *, put_back: bool = True) -> None:
    """`label_suffix`で終わる退避を、片付けの途中か完了の直後に時間切れで止める。`put_back`が偽なら、戻す処理も止める。

    pyfltr: allow-comment
    """
    run_stash = update_dotfiles_stashing._run_worktree_stash

    def stop(*arguments: str) -> object:
        if arguments[0] == "put-back" and not put_back:
            return None
        if arguments[0] != "save" or not arguments[1].endswith(label_suffix):
            return run_stash(*arguments)
        if stopped == "completed":
            assert run_stash(*arguments) is not None
            return None
        with monkeypatch.context() as patcher:
            patcher.setattr(worktree_stash, "_return_cleared", lambda *_arguments: False)
            patcher.setattr(worktree_content, "_move", _raise_interrupt)
            index = update_dotfiles_runtime.git_env().get("GIT_INDEX_FILE")
            with git_environment.index_scope(index), pytest.raises(KeyboardInterrupt):
                worktree_stash.save(arguments[1].partition("=")[2], cwd=update_dotfiles_runtime.DOTFILES_ROOT)
        return None

    monkeypatch.setattr(update_dotfiles_stashing, "_run_worktree_stash", stop)


def _raise_interrupt(*_arguments: object) -> None:
    raise KeyboardInterrupt


@pytest.mark.parametrize("stopped", ["partial", "completed"])
def test_save_stopped_after_clearing_the_worktree_returns_the_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, stopped: str
) -> None:
    """退避が作業ツリーを空にする途中や直後に時間切れで止まっても、変更を戻す。  pyfltr: allow-comment"""
    local, _seed = _pair(tmp_path, monkeypatch)
    _write(local / "other.txt", "更新前の変更\n")
    _git(local, "rm", "--quiet", "tracked.txt")
    _write(local / "memo.txt", "未追跡\n")
    before = _git(local, "status", "--porcelain")
    _stop_save(monkeypatch, "", stopped)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    assert _git(local, "status", "--porcelain") == before
    assert (local / "other.txt").read_text(encoding="utf-8") == "更新前の変更\n"
    assert (local / "memo.txt").read_text(encoding="utf-8") == "未追跡\n"
    assert not _git(local, "for-each-ref", "refs/worktree", "refs/atk/worktree-stash", "refs/stash")


def _run_shown(local: pathlib.Path, guidance: str) -> None:
    """案内のうち、バッククォートで囲んだコマンドを、書いてある順にそのまま実行する。  pyfltr: allow-comment"""
    commands = [shlex.split(command) for command in re.findall(r"`([^`]+)`", guidance)]
    assert commands
    for name, *arguments in commands:
        if name == "atk":
            assert update_dotfiles_stashing._run_worktree_stash(*arguments[1:]) is not None
        else:
            _git(local, *arguments)


@pytest.mark.parametrize("stopped", ["partial", "completed"])
def test_save_and_put_back_both_stopped_shows_where_the_changes_are(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], stopped: str
) -> None:
    """退避も、外れた変更を戻す処理も時間切れで止まった時は、退避の所在と、そのまま動く戻し方を示す。  pyfltr: allow-comment"""
    local, _seed = _pair(tmp_path, monkeypatch)
    _write(local / "other.txt", "更新前の変更\n")
    _write(local / "memo.txt", "未追跡\n")
    before = _git(local, "status", "--porcelain")
    with monkeypatch.context() as patcher:
        _stop_save(patcher, "", stopped, put_back=False)
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    ref = _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree")
    guidance = next(line for line in capsys.readouterr().err.splitlines() if "作業ツリーへ戻さず" in line)
    assert ref in guidance
    _run_shown(local, guidance)
    assert _git(local, "status", "--porcelain") == before
    assert (local / "other.txt").read_text(encoding="utf-8") == "更新前の変更\n"
    assert (local / "memo.txt").read_text(encoding="utf-8") == "未追跡\n"


def _conflicting_edit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, *, interrupt: bool = False
) -> tuple[pathlib.Path, pathlib.Path]:
    local, seed = _pair(tmp_path, monkeypatch)
    _write(local / "tracked.txt", "手元のcommit\n")
    _git(local, "commit", "-am", "local")
    _write(local / "memo.txt", "更新前の変更\n")

    def edit() -> None:
        _write(local / "other.txt", "取得の間の編集\n")
        if interrupt:
            signal.raise_signal(signal.SIGINT)

    _edit_after_pull(monkeypatch, edit)
    return local, seed


@pytest.mark.parametrize("stopped", ["partial", "completed", "add-failed"])
def test_stopped_save_during_the_recovery_keeps_the_edit_and_shows_working_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], stopped: str
) -> None:
    """競合の片付けの退避が止まっても編集が残り、rebaseの途中のまま、示したコマンドがそのまま成功する。

    pyfltr: allow-comment
    """
    local, seed = _conflicting_edit(monkeypatch, tmp_path)
    head = _git(local, "rev-parse", "HEAD")
    with monkeypatch.context() as patcher:
        if stopped == "add-failed":
            change = update_dotfiles_process.run_git_change
            patcher.setattr(update_dotfiles_process, "run_git_change", lambda *words: words[0] != "add" and change(*words))
        else:
            _stop_save(patcher, "-edits", stopped)
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    assert (local / "other.txt").read_text(encoding="utf-8") == "取得の間の編集\n"
    assert _git(local, "status", "--porcelain", "--untracked-files=no")
    guidance = next(line for line in capsys.readouterr().err.splitlines() if "競合からの回復を中止しました" in line)
    steps, _, back = guidance.partition("。更新前に戻す場合")
    _run_shown(local, steps)
    assert _git(local, "status", "--porcelain") == ""
    assert _git(local, "symbolic-ref", "--short", "HEAD") == "master"
    assert _git(local, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")
    assert "+取得の間の編集" in _saved(local)

    _run_shown(local, back)
    assert _git(local, "rev-parse", "HEAD") == head
    assert (local / "memo.txt").read_text(encoding="utf-8") == "更新前の変更\n"


@pytest.mark.parametrize("stopped", ["partial", "completed"])
def test_recovery_save_and_put_back_both_stopped_shows_where_the_edit_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], stopped: str
) -> None:
    """競合の片付けで両方が止まった時も、編集が退避にあることと、そのまま動く戻し方を示す。  pyfltr: allow-comment"""
    local, _seed = _conflicting_edit(monkeypatch, tmp_path)
    with monkeypatch.context() as patcher:
        _stop_save(patcher, "-edits", stopped, put_back=False)
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    lines = capsys.readouterr().err.splitlines()
    stopped_line = next(line for line in lines if "競合からの回復を中止しました" in line)
    assert "変えずに残しています" not in stopped_line
    guidance = next(line for line in lines if "作業ツリーへ戻さず" in line)
    ref = next(
        ref for ref in _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree").splitlines() if "-edits" in ref
    )
    assert ref in guidance and ref in stopped_line
    _run_shown(local, guidance)
    assert (local / "other.txt").read_text(encoding="utf-8") == "取得の間の編集\n"


def test_edit_during_the_recovery_save_can_be_moved_with_the_shown_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """退避の後の編集が移動を止めた時（rebaseは終了済み）も、示したコマンドがそのまま成功する。  pyfltr: allow-comment"""
    local, seed = _pair(tmp_path, monkeypatch)
    _write(local / "tracked.txt", "手元のcommit\n")
    _git(local, "commit", "-am", "local")
    change = update_dotfiles_process.run_git_change

    def edit_before_checkout(*arguments: str) -> bool:
        if arguments[0] == "checkout":
            _write(seed / "other.txt", "後から進んだ上流\n")
            _git(seed, "commit", "-am", "later")
            _git(seed, "push")
            _git(local, "fetch", "--quiet")
            _write(local / "other.txt", "退避の後の編集\n")
        return change(*arguments)

    with monkeypatch.context() as patcher:
        patcher.setattr(update_dotfiles_process, "run_git_change", edit_before_checkout)
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    guidance = next(line for line in capsys.readouterr().err.splitlines() if "競合からの回復を中止しました" in line)
    assert "git rebase --quit" not in guidance
    _run_shown(local, guidance)
    assert "+退避の後の編集" in _saved(local)
    assert (local / "tracked.txt").read_text(encoding="utf-8") == "手元のcommit\n"


@pytest.mark.parametrize("stopped", ["partial", "completed"])
def test_interrupted_pull_with_a_stopped_save_shows_working_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], stopped: str
) -> None:
    local, _seed = _conflicting_edit(monkeypatch, tmp_path, interrupt=True)
    head = _git(local, "rev-parse", "HEAD")
    with monkeypatch.context() as patcher:
        _stop_save(patcher, "-edits", stopped)
        with pytest.raises(KeyboardInterrupt):
            _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30)

    assert (local / "other.txt").read_text(encoding="utf-8") == "取得の間の編集\n"
    _run_shown(local, next(line for line in capsys.readouterr().err.splitlines() if "次を順に実行して" in line))
    assert _git(local, "rev-parse", "HEAD") == head
    assert _git(local, "symbolic-ref", "--short", "HEAD") == "master"
    assert (local / "memo.txt").read_text(encoding="utf-8") == "更新前の変更\n"
    assert "+取得の間の編集" in _saved(local)


def test_unsaved_recovery_branch_shows_where_the_changes_are(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local, _seed = _conflicting_edit(monkeypatch, tmp_path)
    head = _git(local, "rev-parse", "HEAD")
    change = update_dotfiles_process.run_git_change
    with monkeypatch.context() as patcher:
        patcher.setattr(update_dotfiles_process, "run_git_change", lambda *words: words[0] != "branch" and change(*words))
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1

    guidance = next(line for line in capsys.readouterr().err.splitlines() if "復旧用branchを保存できなかった" in line)
    _run_shown(local, guidance)
    assert _git(local, "rev-parse", "HEAD") == head
    assert (local / "memo.txt").read_text(encoding="utf-8") == "更新前の変更\n"
    assert "+取得の間の編集" in _saved(local)


@pytest.mark.parametrize("target", ["first", "recovery"])
def test_edits_while_the_changes_are_being_saved_are_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, target: str
) -> None:
    if target == "recovery":
        local, _seed = _conflicting_edit(monkeypatch, tmp_path)
    else:
        local, _seed = _pair(tmp_path, monkeypatch)
        _write(local / "other.txt", "更新前の変更\n")
    log = tmp_path / "log"
    hook = local / ".git" / "hooks" / "post-index-change"
    run_stash = update_dotfiles_stashing._run_worktree_stash

    def edited_save(*arguments: str) -> object:
        if arguments[0] != "save" or arguments[1].endswith("-edits") is (target == "first"):
            return run_stash(*arguments)
        _write(
            hook,
            f'#!/bin/sh\necho x >> "{log.as_posix()}"\nn=$(wc -l < "{log.as_posix()}" | tr -d " ")\n'
            f'echo "fresh-$n" > "{local.as_posix()}/fresh-$n.txt"\necho "edit-$n" >> "{local.as_posix()}/other.txt"\n',
        )
        hook.chmod(0o755)
        try:
            return run_stash(*arguments)
        finally:
            hook.unlink()

    monkeypatch.setattr(update_dotfiles_stashing, "_run_worktree_stash", edited_save)

    _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30)

    count = len(log.read_text(encoding="utf-8").splitlines())
    assert count > 2
    kept = "\n".join((_saved(local), *(path.read_text(encoding="utf-8") for path in local.glob("*.txt"))))
    lines = {line.removeprefix("+") for line in kept.splitlines()}
    assert {f"{kind}-{number}" for kind in ("fresh", "edit") for number in range(1, count + 1)} <= lines
