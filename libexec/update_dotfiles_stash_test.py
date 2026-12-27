import datetime
import pathlib
import shutil
import subprocess
from typing import Any

import pytest
import update_dotfiles_stash
from agent_toolkit._atk import worktree_stash
from agent_toolkit._common import process_tree
from agent_toolkit._git import command
from agent_toolkit._testing import git_repository

pytestmark = pytest.mark.windows

_NOW = datetime.datetime(2026, 12, 5, 12, tzinfo=datetime.UTC)


@pytest.fixture(autouse=True)
def _leaf_git_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(command, "_launch", subprocess.run)


def _repository(path: pathlib.Path) -> pathlib.Path:
    return git_repository.init_repository(path, initial_branch="main", files={"kept.txt": "base\n"}, commit_message="基準")


def _label(age: datetime.timedelta) -> str:
    return f"update-dotfiles-{int((_NOW - age).timestamp() * 1e9)}-42"


def _save(repository: pathlib.Path, age: datetime.timedelta, content: str = "saved\n") -> str:
    (repository / "kept.txt").write_text(content, encoding="utf-8")
    label = _label(age)
    assert worktree_stash.save(label, cwd=repository) == 0
    return f"refs/worktree/{label}"


def _refs(repository: pathlib.Path) -> list[str]:
    output = git_repository.git_output(
        repository, "for-each-ref", "--format=%(refname)", "refs/worktree/", "refs/atk/worktree-stash/", "refs/heads/"
    )
    return output.splitlines()


def test_expired_backups_are_deleted_and_recent_ones_are_announced(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository = _repository(tmp_path / "repo")
    old = _save(repository, datetime.timedelta(days=8), "old\n")
    old_branch = _label(datetime.timedelta(days=9)).replace("update-dotfiles-", "update-dotfiles-recovery-")
    git_repository.run_git(repository, "branch", old_branch)
    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW - datetime.timedelta(days=8)) == 0
    recent = _save(repository, datetime.timedelta(days=2), "recent\n")
    recent_branch = _label(datetime.timedelta(days=1)).replace("update-dotfiles-", "update-dotfiles-recovery-")
    git_repository.run_git(repository, "branch", recent_branch)
    (repository / "kept.txt").write_text("current\n", encoding="utf-8")
    capsys.readouterr()

    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW) == 0

    remaining = _refs(repository)
    assert recent in remaining
    assert recent.replace("refs/worktree/", "refs/atk/worktree-stash/main/") in remaining
    assert f"refs/heads/{recent_branch}" in remaining
    assert not [ref for ref in remaining if old.removeprefix("refs/worktree/") in ref]
    assert f"refs/heads/{old_branch}" in remaining
    assert (repository / "kept.txt").read_text(encoding="utf-8") == "current\n"
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[0] == f"通知から7日を過ぎた写し1件を削除した: {old}"
    assert "更新前の内容を3件残している（写しは最初の通知 2026-12-05から7日で自動削除）" in lines[1]
    for text in (
        f"git stash apply {recent}",
        f'git show "{recent}:<ファイル名>"',
        f'git show "{recent}^3:<ファイル名>"',
        f"atk worktree-stash drop {recent}",
        f"git log {old_branch}",
        f"git branch -D {old_branch}",
    ):
        assert text in lines[1]
    git_repository.run_git(repository, "checkout", "--", "kept.txt")
    git_repository.run_git(repository, "stash", "apply", recent)
    assert (repository / "kept.txt").read_text(encoding="utf-8") == "recent\n"


def test_nothing_is_printed_without_backups(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository = _repository(tmp_path / "repo")
    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW) == 0
    assert not capsys.readouterr().out


def test_checked_out_recovery_branch_is_kept(tmp_path: pathlib.Path) -> None:
    repository = _repository(tmp_path / "repo")
    branch = _label(datetime.timedelta(days=30)).replace("update-dotfiles-", "update-dotfiles-recovery-")
    git_repository.run_git(repository, "switch", "-c", branch)

    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW) == 0
    assert git_repository.git_output(repository, "symbolic-ref", "--short", "HEAD") == branch


def test_legacy_name_is_announced_then_deleted(tmp_path: pathlib.Path) -> None:
    repository = _repository(tmp_path / "repo")
    (repository / "kept.txt").write_text("legacy\n", encoding="utf-8")
    oid = git_repository.git_output(repository, "stash", "create")
    git_repository.run_git(repository, "update-ref", "refs/worktree/update-dotfiles-legacy", oid)

    assert update_dotfiles_stash.sweep(cwd=repository, now=datetime.datetime.now(datetime.UTC)) == 0
    assert "refs/worktree/update-dotfiles-legacy" in _refs(repository)
    later = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=8)
    assert update_dotfiles_stash.sweep(cwd=repository, now=later) == 0
    assert "refs/worktree/update-dotfiles-legacy" not in _refs(repository)


def test_inconsistent_protection_keeps_both_refs(tmp_path: pathlib.Path) -> None:
    repository = _repository(tmp_path / "repo")
    ref = _save(repository, datetime.timedelta(days=30))
    shared = ref.replace("refs/worktree/", "refs/atk/worktree-stash/main/")
    head = git_repository.git_output(repository, "rev-parse", "HEAD")
    git_repository.run_git(repository, "update-ref", shared, head)

    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW) == 1
    assert {ref, shared} <= set(_refs(repository))


def test_queue_repository_is_not_changed(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = _repository(tmp_path / "repo")
    ref = _save(repository, datetime.timedelta(days=30))
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(repository))

    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW) == 2
    assert ref in _refs(repository)


def test_unconfirmed_queue_repository_is_not_swept(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = _repository(tmp_path / "repo")
    ref = _save(repository, datetime.timedelta(days=30))
    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW - datetime.timedelta(days=8)) == 0
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(repository))
    launch = command._launch
    failed = False

    def stalled_once(arguments: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal failed
        if "--git-common-dir" in arguments and not failed:
            failed = True
            raise process_tree.CommandTimeoutError(arguments, 30)
        return launch(arguments, **kwargs)

    monkeypatch.setattr(command, "_launch", stalled_once)

    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW) == 1
    assert failed and ref in _refs(repository)


def test_changed_ref_aborts_entire_deletion(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = _repository(tmp_path / "repo")
    first = _save(repository, datetime.timedelta(days=30), "first\n")
    second = _save(repository, datetime.timedelta(days=20), "second\n")
    (repository / "kept.txt").write_text("manual\n", encoding="utf-8")
    manual = git_repository.git_output(repository, "stash", "create")
    run = update_dotfiles_stash.git_command.run

    def concurrent_run(arguments: list[str], *args: Any, **kwargs: Any) -> Any:
        if arguments == ["update-ref", "--stdin"]:
            git_repository.run_git(repository, "update-ref", first, manual)
        return run(arguments, *args, **kwargs)

    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW) == 0
    monkeypatch.setattr(update_dotfiles_stash.git_command, "run", concurrent_run)

    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW + datetime.timedelta(days=8)) == 1
    assert git_repository.git_output(repository, "rev-parse", first) == manual
    assert second in _refs(repository)


def test_linked_worktree_sweeps_only_its_own_backups(tmp_path: pathlib.Path) -> None:
    repository = _repository(tmp_path / "repo")
    linked = tmp_path / "linked"
    git_repository.run_git(repository, "worktree", "add", "-b", "linked", str(linked))
    main_ref = _save(repository, datetime.timedelta(days=30), "main\n")
    linked_ref = _save(linked, datetime.timedelta(days=30), "linked\n")

    assert update_dotfiles_stash.sweep(cwd=linked, now=_NOW) == 0
    assert update_dotfiles_stash.sweep(cwd=linked, now=_NOW + datetime.timedelta(days=8)) == 0

    assert main_ref in _refs(repository)
    assert main_ref.replace("refs/worktree/", "refs/atk/worktree-stash/main/") in _refs(repository)
    assert linked_ref not in _refs(linked)
    assert not git_repository.git_output(repository, "for-each-ref", "refs/atk/worktree-stash/linked/")


def test_old_backup_is_announced_before_deletion(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository = _repository(tmp_path / "repo")
    ref = _save(repository, datetime.timedelta(days=60))
    capsys.readouterr()

    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW) == 0
    assert ref in _refs(repository)
    assert "最初の通知 2026-12-05" in capsys.readouterr().out
    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW + datetime.timedelta(days=6)) == 0
    assert ref in _refs(repository)
    assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW + datetime.timedelta(days=8)) == 0
    assert ref not in _refs(repository)


def test_recovery_branches_are_only_announced(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository = _repository(tmp_path / "repo")
    untouched = _label(datetime.timedelta(days=30)).replace("update-dotfiles-", "update-dotfiles-recovery-")
    resumed = untouched + "0"
    git_repository.run_git(repository, "branch", untouched)
    git_repository.run_git(repository, "branch", resumed)
    git_repository.run_git(repository, "switch", resumed)
    (repository / "kept.txt").write_text("user work\n", encoding="utf-8")
    work = git_repository.commit_all(repository, "復旧ブランチでの作業")
    git_repository.run_git(repository, "switch", "main")

    for days in (0, 8, 30):
        assert update_dotfiles_stash.sweep(cwd=repository, now=_NOW + datetime.timedelta(days=days)) == 0
        assert "更新前の内容を2件残している。" in capsys.readouterr().out
    assert git_repository.git_output(repository, "rev-parse", f"refs/heads/{resumed}") == work
    assert f"refs/heads/{untouched}" in _refs(repository)


def test_save_uses_the_index_selected_by_the_update(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = _repository(tmp_path / "repo")
    selected = tmp_path / "index"
    shutil.copyfile(repository / ".git" / "index", selected)
    (repository / "added.txt").write_text("追加\n", encoding="utf-8")
    monkeypatch.chdir(repository)
    monkeypatch.setenv("GIT_INDEX_FILE", str(selected))
    git_repository.run_git(repository, "add", "added.txt")
    before = (repository / ".git" / "index").read_bytes()

    assert update_dotfiles_stash.main(["save", "--label", _label(datetime.timedelta())]) == 0

    assert (repository / ".git" / "index").read_bytes() == before
    assert git_repository.git_output(repository, "ls-files") == "kept.txt"
    assert not (repository / "added.txt").exists()
