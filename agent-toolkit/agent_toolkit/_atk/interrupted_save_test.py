from __future__ import annotations

import json
import multiprocessing
import os
import pathlib

import pytest

from agent_toolkit._atk import config_shared_migration, interrupted_save, research_subscriptions
from agent_toolkit._atk.config_settings import SHARED_SETTINGS_FILENAME
from agent_toolkit._atk.wi import background_sync, sync
from agent_toolkit._atk.wi.mutations import targets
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


def _killed(monkeypatch: pytest.MonkeyPatch, notes: pathlib.Path, *, written: bool = True, **values: str) -> None:
    """後始末を通さずに終わるプロセスで、commitの直前か作業ツリーへ書く直前に保存を止める。  pyfltr: allow-comment"""

    def stop(*_args: object, **_kwargs: object) -> None:
        os._exit(9)

    with monkeypatch.context() as patch:
        if written:
            patch.setattr(sync, "commit_and_push", stop)
        else:
            patch.setattr("agent_toolkit._common.atomic_file._replace", stop)
        process = multiprocessing.get_context("fork").Process(target=_save, args=(notes,), kwargs=values)
        process.start()
        process.join(30)
    assert process.exitcode == 9


@pytest.mark.skipif(not hasattr(os, "fork"), reason="後始末を通さない終了をforkで作る")
class TestKilledSave:
    def test_next_save_keeps_both_values(self, clones, monkeypatch) -> None:
        remote, notes, _other = clones
        _killed(monkeypatch, notes, glatasks_url="http://a")
        assert git.git_output(notes, "status", "--porcelain")

        assert _save(notes, glatasks_list_name="x")

        assert _shared(remote, "main") == {"glatasks_url": "http://a", "glatasks_list_name": "x"}
        assert not git.git_output(notes, "status", "--porcelain")

    @pytest.mark.parametrize("via", ["pull", "commit", "background"])
    @pytest.mark.parametrize("remote_values", [{}, {"glatasks_list_name": "remote"}], ids=["other-file", "settings"])
    def test_sync_continues_after_other_host_pushes(self, clones, monkeypatch, via: str, remote_values: dict[str, str]) -> None:
        remote, notes, other = clones
        _killed(monkeypatch, notes, glatasks_url="http://a")
        _advance(other, **remote_values)

        if via == "background":
            assert background_sync.run(notes)
            assert background_sync.read_status(notes)["state"] == "synced"
        else:
            with sync.repo_lock(notes):
                if via == "commit":
                    (notes / "memo.md").write_text("回答\n", encoding="utf-8")
                    sync.commit_and_push(notes, "回答", ["memo.md"])
                    assert git.git_output(remote, "show", "main:memo.md") == "回答"
                else:
                    sync.pull(notes)

        assert (notes / "elsewhere.md").exists()
        assert _shared(notes) == {"glatasks_url": "http://a", **remote_values}
        assert not git.git_output(notes, "status", "--porcelain")

    def test_save_stopped_before_writing_is_cancelled(self, clones, monkeypatch) -> None:
        _remote, notes, _other = clones
        _killed(monkeypatch, notes, written=False, glatasks_url="http://a")
        assert _save(notes, glatasks_list_name="x")
        assert _shared(notes) == {"glatasks_list_name": "x"}

    def test_edit_after_interruption_is_kept(self, clones, monkeypatch) -> None:
        _remote, notes, _other = clones
        _killed(monkeypatch, notes, glatasks_url="http://a")
        edited = '{"glatasks_url": "http://edited"}\n'
        _assert_edit_is_kept(notes, edited)


def _assert_edit_is_kept(notes: pathlib.Path, edited: str) -> None:
    path = notes / SHARED_SETTINGS_FILENAME
    path.write_text(edited, encoding="utf-8")
    head = git.git_output(notes, "rev-parse", "HEAD")
    with pytest.raises(ActionableError, match="未保存の変更") as error:
        _save(notes, glatasks_list_name="x")
    assert "atk wi commit" in error.value.next_action
    with sync.repo_lock(notes):
        sync.pull(notes)
    assert (path.read_text(encoding="utf-8"), git.git_output(notes, "rev-parse", "HEAD")) == (edited, head)

    # 案内の操作で、手で編集した値を残したまま次の保存へ進める。  pyfltr: allow-comment
    targets.commit_entries(notes)
    assert _save(notes, glatasks_list_name="x")
    assert _shared(notes) == json.loads(edited) | {"glatasks_list_name": "x"}


def test_hand_edit_is_kept(clones) -> None:
    _assert_edit_is_kept(clones[1], '{"glatasks_url": "http://edited"}\n')


@pytest.mark.parametrize("existing", [True, False], ids=["existing", "new"])
def test_keyboard_interrupt_restores_saved_content(clones, monkeypatch, existing: bool) -> None:
    _remote, notes, _other = clones
    path = notes / (SHARED_SETTINGS_FILENAME if existing else "atk-repository-short-names/a.json")
    before = path.read_text(encoding="utf-8") if existing else None

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(sync, "commit_and_push", interrupt)
    with sync.repo_lock(notes), pytest.raises(KeyboardInterrupt):
        config_shared_migration.commit_values(path, {"name": "x"}, "保存", notes_root=notes)
    assert (path.read_text(encoding="utf-8") if path.exists() else None) == before
    assert not git.git_output(notes, "status", "--porcelain")


def test_interrupted_research_subscription_does_not_block_next_update(clones) -> None:
    _remote, notes, _other = clones
    interrupted_save.write(notes, notes / research_subscriptions.FILENAME, '{"queries": ["a"]}\n')
    updated = research_subscriptions.update(add={"queries": ("b",)}, remove={})
    assert tuple(updated["queries"]) == ("a", "b")
