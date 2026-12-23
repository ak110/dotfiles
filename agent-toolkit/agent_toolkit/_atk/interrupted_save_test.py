from __future__ import annotations

import itertools
import json
import multiprocessing
import os
import pathlib

import pytest

from agent_toolkit._atk import config_shared_migration, interrupted_save, plans_wi_review
from agent_toolkit._atk.config_settings import SHARED_SETTINGS_FILENAME
from agent_toolkit._atk.wi import background_sync, sync
from agent_toolkit._atk.wi.mutations import targets
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import atomic_file
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository as git


@pytest.fixture(name="clones")
def _clones(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    remote = git.init_bare_repository(tmp_path / "remote.git")
    notes = git.init_repository(
        tmp_path / "notes",
        initial_branch="main",
        origin=str(remote),
        files={SHARED_SETTINGS_FILENAME: "{}\n", "memo.md": "base\n"},
        commit_message="initialize",
    )
    git.run_git(notes, "push", "-u", "origin", "main")
    other = tmp_path / "other"
    git.run_git(tmp_path, "clone", "--quiet", str(remote), str(other))
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(background_sync.state_paths, "state_dir", lambda: tmp_path / "state")
    return remote, notes, other


def _save(notes: pathlib.Path, **values: str) -> bool:
    return config_shared_migration.update_shared_settings(notes / SHARED_SETTINGS_FILENAME, lambda current: current | values)


def _shared(root: pathlib.Path, revision: str = "HEAD") -> dict[str, str]:
    return json.loads(git.git_output(root, "show", f"{revision}:{SHARED_SETTINGS_FILENAME}"))


def _advance(other: pathlib.Path, **values: str) -> None:
    (other / "elsewhere.md").write_text("別の場所\n", encoding="utf-8")
    if values:
        path = other / SHARED_SETTINGS_FILENAME
        path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) | values, indent=2) + "\n", encoding="utf-8")
    git.commit_all(other, "別の場所の変更")
    git.run_git(other, "push", "--quiet")


_KILLED_VALUES = {"glatasks_url": "http://a"}
_SETTINGS_NAME = "atk-repository-short-names/a.json"
_TABLE = "wi-abcdef0-20261224-000000-000.exec-review.tsv"


def _killed(monkeypatch: pytest.MonkeyPatch, notes: pathlib.Path, *, at: str = "commit", new_file: bool = False) -> None:
    """後始末を通さずに終わるプロセスで、設定の保存を`at`の段階で止める。

    `record`は控えの置き換え、`write`は設定ファイルの置き換え、`commit`はcommitのそれぞれ直前、`committed`はcommitの直後。
    pyfltr: allow-comment
    """
    path = notes / (_SETTINGS_NAME if new_file else SHARED_SETTINGS_FILENAME)
    destination = {"record": notes / ".git" / "agent-toolkit-save.json", "write": path}.get(at)
    replace, commit = atomic_file._replace, interrupted_save._commit

    def stop_replace(source: str, target: pathlib.Path) -> None:
        if target == destination:
            os._exit(9)
        replace(source, target)

    def stop_commit(root: pathlib.Path, tracked: str, message: str) -> None:
        if at == "committed":
            commit(root, tracked, message)
        os._exit(9)

    def save() -> None:
        with sync.repo_lock(notes):
            config_shared_migration.commit_values(path, _KILLED_VALUES, "保存", notes_root=notes)

    with monkeypatch.context() as patch:
        patch.setattr(atomic_file, "_replace", stop_replace)
        patch.setattr(interrupted_save, "_commit", stop_commit)
        process = multiprocessing.get_context("fork").Process(target=save)
        process.start()
        process.join(30)
    assert process.exitcode == 9
    status = git.git_output(notes, "status", "--porcelain", "--untracked-files=all")
    assert {"write": f".{path.name}.", "commit": path.name}.get(at, "") in status
    assert bool(status) == (at in ("write", "commit"))


def _sync_through(via: str, notes: pathlib.Path, remote: pathlib.Path) -> None:
    if via == "background":
        assert background_sync.run(notes)
        assert background_sync.read_status(notes)["state"] == "synced"
    elif via == "table-checkout":
        # 表がないことは同期の後に分かる。  # pyfltr: allow-comment
        with pytest.raises(WebInputError, match="保存済みレビュー表を読めません"):
            plans_wi_review.checkout_wi_review(notes, pathlib.Path("2026/12", _TABLE), None, directory=None)
    elif via == "table-save":
        table = notes.parent / _TABLE
        table.write_text("表\n", encoding="utf-8")
        assert plans_wi_review.archive_review(notes, "wi-processing-lists", table)["synced"]
    else:
        with sync.repo_lock(notes):
            if via == "commit":
                (notes / "memo.md").write_text("回答\n", encoding="utf-8")
                sync.commit_and_push(notes, "回答", ["memo.md"])
                assert git.git_output(remote, "show", "main:memo.md") == "回答"
            else:
                sync.pull(notes)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="後始末を通さない終了をforkで作る")
class TestKilledSave:
    def test_next_save_keeps_both_values(self, clones, monkeypatch) -> None:
        remote, notes, _other = clones
        _killed(monkeypatch, notes)
        assert _save(notes, glatasks_list_name="x")
        assert _shared(remote, "main") == _KILLED_VALUES | {"glatasks_list_name": "x"}
        assert not git.git_output(notes, "status", "--porcelain")

    @pytest.mark.parametrize(
        ("via", "at"),
        [
            *itertools.product(["pull", "commit", "background"], ["record", "write", "commit", "committed"]),
            *itertools.product(["table-checkout", "table-save"], ["write", "commit"]),
        ],
    )
    def test_diverged_sync_continues(self, clones, monkeypatch, via: str, at: str) -> None:
        remote, notes, other = clones
        git.commit_all(notes, "未送信")
        _killed(monkeypatch, notes, at=at)
        _advance(other, glatasks_list_name="remote")

        _sync_through(via, notes, remote)

        assert (notes / "elsewhere.md").exists()
        saved = _KILLED_VALUES if at in ("commit", "committed") else {}
        assert _shared(notes) == {**saved, "glatasks_list_name": "remote"}
        assert not git.git_output(notes, "status", "--porcelain", "--untracked-files=all")
        assert not (notes / ".git" / "agent-toolkit-save.json").exists()

    @pytest.mark.parametrize("at", ["write", "commit"])
    def test_diverged_sync_continues_after_new_file(self, clones, monkeypatch, at: str) -> None:
        remote, notes, other = clones
        git.commit_all(notes, "未送信")
        _killed(monkeypatch, notes, at=at, new_file=True)
        _advance(other)
        _sync_through("pull", notes, remote)
        assert (notes / "elsewhere.md").exists()
        assert (notes / _SETTINGS_NAME).exists() == (at == "commit")
        assert not git.git_output(notes, "status", "--porcelain", "--untracked-files=all")

    @pytest.mark.parametrize("at", ["write", "commit"])
    @pytest.mark.parametrize("staged", [True, False], ids=["staged", "unstaged"])
    def test_edit_after_interruption_is_kept(self, clones, monkeypatch, at: str, staged: bool) -> None:
        _remote, notes, _other = clones
        _killed(monkeypatch, notes, at=at)
        _assert_edit_is_kept(notes, staged=staged)

    def test_unusable_commit_does_not_block_sync(self, clones, monkeypatch) -> None:
        remote, notes, other = clones
        _killed(monkeypatch, notes)
        _advance(other)
        hook = notes / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        _sync_through("pull", notes, remote)
        assert (notes / "elsewhere.md").exists()
        assert not git.git_output(notes, "status", "--porcelain")


def test_unreadable_record_does_not_block_save(clones) -> None:
    _remote, notes, _other = clones
    (notes / ".git" / "agent-toolkit-save.json").write_text("", encoding="utf-8")
    assert _save(notes, glatasks_list_name="x")


def _assert_edit_is_kept(notes: pathlib.Path, *, staged: bool) -> None:
    path = notes / SHARED_SETTINGS_FILENAME
    edited = '{"glatasks_url": "http://edited"}\n'
    path.write_text(edited, encoding="utf-8")
    if staged:
        git.run_git(notes, "add", SHARED_SETTINGS_FILENAME)
    head = git.git_output(notes, "rev-parse", "HEAD")
    with pytest.raises(ActionableError, match="未保存の変更") as error:
        _save(notes, glatasks_list_name="x")
    assert "atk wi commit" in error.value.next_action
    with sync.repo_lock(notes):
        sync.push_pending_commits(notes)
        sync.pull(notes)
    background_sync.run(notes)
    assert (path.read_text(encoding="utf-8"), git.git_output(notes, "rev-parse", "HEAD")) == (edited, head)
    assert bool(git.git_output(notes, "diff", "--cached", "--name-only")) == staged

    # 案内の操作で、手で編集した値を残したまま次の保存へ進める。  pyfltr: allow-comment
    targets.commit_entries(notes)
    assert _save(notes, glatasks_list_name="x")
    assert _shared(notes) == json.loads(edited) | {"glatasks_list_name": "x"}


@pytest.mark.parametrize("staged", [True, False], ids=["staged", "unstaged"])
def test_hand_edit_is_kept(clones, staged: bool) -> None:
    _assert_edit_is_kept(clones[1], staged=staged)


def test_hand_staged_new_file_is_kept(clones) -> None:
    _remote, notes, _other = clones
    path = notes / _SETTINGS_NAME
    path.parent.mkdir()
    path.write_text("{}\n", encoding="utf-8")
    git.run_git(notes, "add", _SETTINGS_NAME)
    with sync.repo_lock(notes):
        sync.pull(notes)
    assert git.git_output(notes, "status", "--porcelain") == f"A  {_SETTINGS_NAME}"


@pytest.mark.parametrize("existing", [True, False], ids=["existing", "new"])
def test_keyboard_interrupt_restores_saved_content(clones, monkeypatch, existing: bool) -> None:
    _remote, notes, _other = clones
    path = notes / (SHARED_SETTINGS_FILENAME if existing else _SETTINGS_NAME)
    before = path.read_text(encoding="utf-8") if existing else None

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(interrupted_save, "_commit", interrupt)
    with sync.repo_lock(notes), pytest.raises(KeyboardInterrupt):
        config_shared_migration.commit_values(path, {"name": "x"}, "保存", notes_root=notes)
    assert (path.read_text(encoding="utf-8") if path.exists() else None) == before
    assert not git.git_output(notes, "status", "--porcelain")
