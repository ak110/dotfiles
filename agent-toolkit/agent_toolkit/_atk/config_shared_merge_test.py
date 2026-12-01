from __future__ import annotations

import json
import pathlib
import threading
import time

import pytest

from agent_toolkit._atk import claude_connection, config_settings, config_shared_merge, config_shared_migration, git_sync
from agent_toolkit._atk import config as config_module
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.config_support import _isolate_platformdirs

__all__ = ["_isolate_platformdirs"]

_OFFLINE_VALUE = "claude:opus/high"
_REMOTE_VALUE = "claude:sonnet/medium"


@pytest.mark.parametrize(
    ("ours", "theirs", "expected", "kept"),
    [
        ({"a": "1", "b": "remote"}, {"a": "local", "b": "0"}, {"a": "local", "b": "remote"}, []),
        ({"a": "remote", "b": "0"}, {"a": "local", "b": "0"}, {"a": "remote", "b": "0"}, ["a"]),
        ({"a": "1", "b": "0"}, {"b": "0"}, {"b": "0"}, []),
        (
            {"a": "1", "b": "0", "c": "remote"},
            {"a": "1", "b": "0", "d": "local"},
            {"a": "1", "b": "0", "c": "remote", "d": "local"},
            [],
        ),
        (
            {"repositories": json.dumps({"x": {"v": 2}, "y": {"v": 1}})},
            {"repositories": json.dumps({"x": {"v": 1}, "y": {"v": 3}})},
            {"repositories": json.dumps({"x": {"v": 2}, "y": {"v": 3}}, sort_keys=True)},
            [],
        ),
        (
            {"repositories": json.dumps({"x": {"v": 2}, "y": {"v": 1}})},
            {"repositories": json.dumps({"x": {"v": 3}, "y": {"v": 1}})},
            {"repositories": json.dumps({"x": {"v": 2}, "y": {"v": 1}}, sort_keys=True)},
            ["repositories.x"],
        ),
    ],
)
def test_merge_applies_local_changes_and_keeps_remote_on_same_key(ours, theirs, expected, kept) -> None:
    base = {"a": "1", "b": "0", "repositories": json.dumps({"x": {"v": 1}, "y": {"v": 1}})}
    base = {key: value for key, value in base.items() if key in ours or key in theirs}
    assert config_shared_merge.merge(base, ours, theirs) == (expected, kept)


@pytest.fixture(name="clones")
def _clones(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """共有先、この環境のprivate-notes、別の環境のcloneを作る。共有設定の2キーは隣り合う行に置く。  pyfltr: allow-comment"""
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        tmp_path / "notes",
        initial_branch="main",
        origin=str(remote),
        files={
            "atk-config.json": json.dumps({"review_model": "codex:sol/medium", "write_model": "codex:sol/medium"}, indent=2)
            + "\n",
            "memo.md": "base\n",
        },
        commit_message="initialize",
    )
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    other = tmp_path / "other"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(other))
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    return remote, notes, other


def _save_offline(notes: pathlib.Path, remote: pathlib.Path, updates: dict[str, str]) -> None:
    git_repository.run_git(notes, "remote", "set-url", "origin", str(remote.parent / "unreachable.git"))
    path = notes / "atk-config.json"
    assert config_shared_migration.update_shared_settings(path, lambda current: current | updates, allow_offline=True)
    git_repository.run_git(notes, "remote", "set-url", "origin", str(remote))
    assert git_repository.git_output(notes, "rev-list", "--count", "@{u}..HEAD") == "1"


def _push_from_other(other: pathlib.Path, updates: dict[str, str], files: dict[str, str] | None = None) -> None:
    path = other / "atk-config.json"
    path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) | updates, indent=2) + "\n", encoding="utf-8")
    for name, content in (files or {}).items():
        (other / name).write_text(content, encoding="utf-8")
    git_repository.commit_all(other, "change on other")
    git_repository.run_git(other, "push", "--quiet")


def _recover(notes: pathlib.Path, via: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if via == "push":
        with wi_sync.repo_lock(notes):
            wi_sync.push_pending_commits(notes)
    elif via == "background":
        monkeypatch.setattr(background_sync.state_paths, "state_dir", lambda: notes.parent / "state")
        assert background_sync.run(notes)
        assert background_sync.read_status(notes)["state"] == "synced"
    else:
        config_module.update_settings({"action": "set", "key": "codex_payg_provider", "value": "custom-payg"})


def _shared(remote: pathlib.Path) -> dict[str, str]:
    return json.loads(git_repository.git_output(remote, "show", "main:atk-config.json"))


@pytest.mark.parametrize("via", ["push", "background", "config_set"])
def test_offline_change_and_remote_change_of_other_keys_both_remain(clones, capsys, monkeypatch, via) -> None:
    remote, notes, other = clones
    _save_offline(notes, remote, {"review_model": _OFFLINE_VALUE})
    _push_from_other(other, {"write_model": _REMOTE_VALUE})
    capsys.readouterr()

    _recover(notes, via, monkeypatch)

    shared = _shared(remote)
    assert (shared["review_model"], shared["write_model"]) == (_OFFLINE_VALUE, _REMOTE_VALUE)
    assert git_repository.git_output(notes, "rev-list", "--count", "@{u}..HEAD") == "0"
    assert not git_sync.is_rebase_in_progress(notes)
    assert "CONFLICT" not in capsys.readouterr().err


@pytest.mark.parametrize("via", ["push", "background", "config_set"])
def test_same_key_keeps_value_that_reached_remote_first_and_hides_values(clones, capsys, monkeypatch, via) -> None:
    remote, notes, other = clones
    _save_offline(notes, remote, {"write_model": _OFFLINE_VALUE})
    _push_from_other(other, {"write_model": _REMOTE_VALUE})
    capsys.readouterr()

    _recover(notes, via, monkeypatch)

    assert _shared(remote)["write_model"] == _REMOTE_VALUE
    assert git_repository.git_output(notes, "rev-list", "--count", "@{u}..HEAD") == "0"
    err = capsys.readouterr().err
    assert "write_model" in err
    assert "atk config set" in err
    assert _OFFLINE_VALUE not in err
    assert _REMOTE_VALUE not in err


def test_shared_settings_stay_readable_while_other_conflict_stops_sync(clones, monkeypatch, capsys) -> None:
    remote, notes, other = clones
    git_repository.run_git(notes, "remote", "set-url", "origin", str(remote.parent / "unreachable.git"))
    (notes / "atk-config.json").write_text(
        json.dumps({"review_model": _OFFLINE_VALUE, "write_model": "codex:sol/medium"}, indent=2) + "\n", encoding="utf-8"
    )
    (notes / "memo.md").write_text("local\n", encoding="utf-8")
    git_repository.commit_all(notes, "offline change")
    git_repository.run_git(notes, "remote", "set-url", "origin", str(remote))
    _push_from_other(other, {"write_model": _REMOTE_VALUE}, {"memo.md": "remote\n"})
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_args, **_kwargs: True)
    capsys.readouterr()

    with wi_sync.repo_lock(notes), pytest.raises(Exception, match="."):
        wi_sync.push_pending_commits(notes)

    assert git_sync.is_rebase_in_progress(notes)
    loaded = config_settings.load_shared_settings(notes / "atk-config.json")
    assert (loaded["review_model"], loaded["write_model"]) == (_OFFLINE_VALUE, _REMOTE_VALUE)
    assert claude_connection.candidates("delegate", cli=True).require_first().kind == "inherit"
    assert claude_connection.isolation_env_files() == ()
    err = capsys.readouterr().err
    assert "memo.md" in err
    assert _OFFLINE_VALUE not in err


def test_rebase_left_by_old_version_on_shared_settings_resumes_on_next_sync(clones) -> None:
    remote, notes, other = clones
    _save_offline(notes, remote, {"review_model": _OFFLINE_VALUE})
    _push_from_other(other, {"write_model": _REMOTE_VALUE})
    git_repository.run_git(notes, "fetch", "--quiet")
    assert git_repository.run_git(notes, "rebase", "@{u}", check=False).returncode != 0
    assert git_sync.is_rebase_in_progress(notes)

    with wi_sync.repo_lock(notes):
        wi_sync.ensure_mutation_allowed(notes)
        wi_sync.push_pending_commits(notes)

    shared = _shared(remote)
    assert (shared["review_model"], shared["write_model"]) == (_OFFLINE_VALUE, _REMOTE_VALUE)
    assert not git_sync.is_rebase_in_progress(notes)


def test_shared_settings_write_waits_for_running_worker(clones, monkeypatch) -> None:
    """workerはロックの外で送信するため、共有設定の同期の送信はworkerの終了を待ってから行う。  pyfltr: allow-comment"""
    remote, notes, _ = clones
    monkeypatch.setattr(background_sync.state_paths, "state_dir", lambda: notes.parent / "state")
    held = threading.Event()
    events: list[str] = []

    def worker() -> None:
        with background_sync.exclusive(notes):
            held.set()
            time.sleep(0.5)
            events.append("worker-finished")

    thread = threading.Thread(target=worker)
    thread.start()
    assert held.wait(5)
    path = notes / "atk-config.json"
    assert config_shared_migration.update_shared_settings(path, lambda current: current | {"write_model": _REMOTE_VALUE})
    events.append("write-finished")
    thread.join()
    assert events == ["worker-finished", "write-finished"]
    assert _shared(remote)["write_model"] == _REMOTE_VALUE
