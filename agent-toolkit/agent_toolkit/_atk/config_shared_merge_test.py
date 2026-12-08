from __future__ import annotations

import json
import pathlib
import threading
from typing import Any

import filelock
import pytest

from agent_toolkit import atk
from agent_toolkit._atk import (
    claude_connection,
    config_accounts,
    config_repositories,
    config_repository_readers,
    config_settings,
    config_shared_merge,
    config_shared_migration,
    git_sync,
)
from agent_toolkit._atk import config as config_module
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.config_support import _isolate_platformdirs

__all__ = ["_isolate_platformdirs"]

_OFFLINE_VALUE = "claude:opus/high"
_REMOTE_VALUE = "claude:sonnet/medium"
_SIGNAL_SECONDS = 5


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


def _accounts(**rows: dict[str, str]) -> dict[str, str]:
    return {"account_settings": json.dumps({key.replace("_", ":"): row for key, row in rows.items()})}


@pytest.mark.parametrize(
    ("ours", "theirs", "expected", "kept"),
    [
        (
            _accounts(claude_a={"claude_worker_quota_guard": "false"}),
            _accounts(claude_a={"claude_worker_quota_guard": "true"}, claude_b={"claude_worker_quota_guard": "false"}),
            _accounts(claude_a={"claude_worker_quota_guard": "false"}, claude_b={"claude_worker_quota_guard": "false"}),
            [],
        ),
        (
            _accounts(claude_a={"claude_worker_quota_guard": "false"}),
            _accounts(claude_a={"claude_worker_quota_guard": "true", "claude_worker_quota_margin_percent": "20"}),
            _accounts(claude_a={"claude_worker_quota_guard": "false", "claude_worker_quota_margin_percent": "20"}),
            [],
        ),
        (
            _accounts(claude_a={"claude_worker_quota_guard": "false", "claude_worker_quota_margin_percent": "5"}),
            _accounts(claude_a={"claude_worker_quota_guard": "true", "claude_worker_quota_margin_percent": "20"}),
            _accounts(claude_a={"claude_worker_quota_guard": "false", "claude_worker_quota_margin_percent": "5"}),
            ["account_settings.claude:a.claude_worker_quota_margin_percent"],
        ),
        (
            _accounts(claude_a={"claude_worker_quota_guard": "true"}),
            _accounts(),
            _accounts(),
            [],
        ),
    ],
    ids=("other-account", "other-key", "same-key", "cleared-row"),
)
def test_merge_keeps_both_hosts_changes_to_different_account_settings(ours, theirs, expected, kept) -> None:
    """別のアカウントや別の設定キーへの変更は両方を残し、同じキーだけ共有先の値を採用する。  pyfltr: allow-comment"""
    base = _accounts(claude_a={"claude_worker_quota_guard": "true"})
    merged, kept_keys = config_shared_merge.merge(base, ours, theirs)
    assert json.loads(merged["account_settings"]) == json.loads(expected["account_settings"])
    assert kept_keys == kept


@pytest.mark.parametrize("reverse", (False, True), ids=("ours-old-version", "ours-new-version"))
def test_merge_keeps_both_hosts_rows_when_both_create_account_settings(reverse: bool) -> None:
    """基点に表が無く、両方の端末が表を初めて作った時も、表全体の競合にせず両方の行を残す。  pyfltr: allow-comment"""
    old_version = _accounts(claude_a={"claude_worker_quota_guard": "false"})
    new_version = {"account_settings": json.dumps({"claude:b": {"claude_future_guard": "true"}, "future:x": {"k": "1"}})}
    ours, theirs = (new_version, old_version) if reverse else (old_version, new_version)
    merged, kept_keys = config_shared_merge.merge({"orchestrate_model": "claude:opus"}, ours, theirs)
    assert json.loads(merged["account_settings"]) == {
        "claude:a": {"claude_worker_quota_guard": "false"},
        "claude:b": {"claude_future_guard": "true"},
        "future:x": {"k": "1"},
    }
    assert kept_keys == []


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
        config_module.update_settings({"action": "set", "key": "session_review_auto_start", "value": "false"})


def _shared(remote: pathlib.Path) -> dict[str, str]:
    return json.loads(git_repository.git_output(remote, "show", "main:atk-config.json"))


def test_short_names_share_without_changing_the_existing_registry(clones, monkeypatch: pytest.MonkeyPatch) -> None:
    remote, notes, other = clones
    repo = "github.com/team/long-repo"
    monkeypatch.setattr(config_repository_readers, "require_compatible_readers", lambda *_args, **_kwargs: None)
    config_module.update_settings({"action": "repo", "operation": "add", "repo": repo, "edit": "awi"})
    base = _shared(remote)
    config_module.update_settings({"action": "repo", "operation": "set", "repo": repo, "short_name": "共有"})
    assert _shared(remote) == base
    name = config_repositories.shared_short_name_path(notes / "atk-config.json", repo)
    assert config_repositories.read_short_name(name) == {"name": "共有"}
    git_repository.run_git(other, "pull", "--ff-only")
    with monkeypatch.context() as second_host:
        second_host.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(other))
        registered = config_settings.repository_settings(check_paths=False, read_only=True)
        assert registered[repo]["short_name"] == "共有"
        assert registered[repo]["edit"] == "awi"
    config_module.update_settings({"action": "repo", "operation": "set", "repo": repo, "short_name": ""})
    assert config_repositories.read_short_name(name) == {}
    assert _shared(remote) == base


@pytest.mark.parametrize("resend", (False, True), ids=("name-only", "unchanged-form-values"))
def test_only_short_name_is_saved_while_repository_changes_are_blocked(clones, monkeypatch, resend) -> None:
    remote, notes, _ = clones
    repo = "github.com/team/long-repo"
    base_args = {"action": "repo", "repo": repo}
    with monkeypatch.context() as ready:
        ready.setattr(config_repository_readers, "require_compatible_readers", lambda *_args, **_kwargs: None)
        config_module.update_settings({**base_args, "operation": "add", "edit": "awi"})
    before_shared = _shared(remote)
    local_file = config_settings.config_file_path()
    local_before = local_file.read_bytes() if local_file.is_file() else None

    def unavailable(*_args, **_kwargs) -> None:
        raise ActionableError("fixture: 登録変更を保留", next_action="互換受付の回復後に再実行する")

    monkeypatch.setattr(config_repository_readers, "require_compatible_readers", unavailable)
    unchanged = {"edit": "awi", "process_loop": False} if resend else {}
    change_name = {**base_args, "operation": "set", **unchanged, "short_name": "表示"}
    config_module.update_settings(change_name)
    short_name = config_repositories.shared_short_name_path(notes / "atk-config.json", repo)
    assert config_repositories.read_short_name(short_name) == {"name": "表示"}
    with pytest.raises(ActionableError, match="登録変更を保留"):
        config_module.update_settings({**change_name, "edit": "allow", "short_name": "保存しない"})
    assert config_repositories.read_short_name(short_name) == {"name": "表示"}
    with pytest.raises(ValueError, match="未登録"):
        config_module.update_settings({**change_name, "repo": "github.com/team/unregistered"})
    config_module.update_settings({**change_name, "short_name": ""})
    assert config_repositories.read_short_name(short_name) == {}
    assert _shared(remote) == before_shared
    assert (local_file.read_bytes() if local_file.is_file() else None) == local_before


def test_short_name_sync_failure_is_not_reported_as_saved(clones, monkeypatch) -> None:
    remote, _, _ = clones
    repo = "github.com/team/long-repo"
    base_args = {"action": "repo", "repo": repo}
    with monkeypatch.context() as ready:
        ready.setattr(config_repository_readers, "require_compatible_readers", lambda *_args, **_kwargs: None)
        config_module.update_settings({**base_args, "operation": "add", "edit": "awi"})
    before_shared = _shared(remote)
    before_remote = git_repository.git_output(remote, "rev-parse", "main")
    monkeypatch.setattr(config_shared_migration, "_push_pending", lambda *_args, **_kwargs: False)
    with pytest.raises(ActionableError, match="共有先へ同期できていない"):
        config_module.update_settings({**base_args, "operation": "set", "short_name": "未同期"})
    assert _shared(remote) == before_shared
    assert git_repository.git_output(remote, "rev-parse", "main") == before_remote


def test_cli_reports_short_name_instead_of_repository_registration(clones, monkeypatch, capsys) -> None:
    repo = "github.com/team/long-repo"
    with monkeypatch.context() as ready:
        ready.setattr(config_repository_readers, "_prepare", lambda: config_repository_readers._ReaderReadiness.READY)
        config_module.update_settings({"action": "repo", "repo": repo, "operation": "add", "edit": "awi"})
    monkeypatch.setattr(config_repository_readers, "_prepare", lambda: config_repository_readers._ReaderReadiness.LEGACY_IN_USE)
    capsys.readouterr()
    with pytest.raises(SystemExit, match="2"):
        atk.main(["config", "repos", "set", repo, "--edit", "allow", "--short-name", "表示"])
    blocked = capsys.readouterr()
    assert "変更の指定を --short-name だけにして実行" in blocked.err
    assert "「保存」を押" not in blocked.err
    with pytest.raises(SystemExit, match="0"):
        atk.main(["config", "repos", "set", repo, "--short-name", "表示"])
    captured = capsys.readouterr()
    assert "ワークアイテム画面の短縮名を保存した" in captured.out
    assert "repository登録を更新した" not in captured.out


def test_first_short_name_writes_on_separate_hosts_do_not_conflict(clones, monkeypatch: pytest.MonkeyPatch) -> None:
    remote, notes, other = clones
    first, second = ("github.com/team/one", "github.com/team/two")
    monkeypatch.setattr(config_repository_readers, "require_compatible_readers", lambda *_args, **_kwargs: None)
    for repo in (first, second):
        config_module.update_settings({"action": "repo", "operation": "add", "repo": repo, "edit": "awi"})
    registry = _shared(remote)
    git_repository.run_git(other, "pull", "--ff-only")
    push = config_shared_migration._push_pending
    interleaved = False

    def push_with_another_host(root: pathlib.Path, *, allow_offline: bool) -> bool:
        nonlocal interleaved
        if root == notes and not interleaved:
            interleaved = True
            with monkeypatch.context() as second_host:
                second_host.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(other))
                config_module.update_settings({"action": "repo", "operation": "set", "repo": second, "short_name": "別"})
        return push(root, allow_offline=allow_offline)

    monkeypatch.setattr(config_shared_migration, "_push_pending", push_with_another_host)
    config_module.update_settings({"action": "repo", "operation": "set", "repo": first, "short_name": "共通"})
    assert interleaved and not git_sync.is_rebase_in_progress(notes)
    git_repository.run_git(other, "pull", "--ff-only")
    for clone in (notes, other):
        with monkeypatch.context() as host:
            host.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(clone))
            names = config_settings.repository_settings(check_paths=False, read_only=True)
            assert {repo: names[repo]["short_name"] for repo in (first, second)} == {first: "共通", second: "別"}
    assert _shared(remote) == registry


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
    release = threading.Event()
    contended = threading.Event()
    events: list[str] = []
    written: list[bool] = []

    class _ContentionObservedLock(filelock.FileLock):
        """workerとの排他のロックを保持中に、別の呼び出しが取得を試みた時点を合図する。  pyfltr: allow-comment"""

        def acquire(self, *args: Any, **kwargs: Any) -> Any:
            if pathlib.Path(self.lock_file).parent.name == "wi-sync":
                try:
                    return super().acquire(timeout=0)
                except filelock.Timeout:
                    contended.set()
            return super().acquire(*args, **kwargs)

    monkeypatch.setattr(filelock, "FileLock", _ContentionObservedLock)

    def worker() -> None:
        with background_sync.exclusive(notes):
            held.set()
            release.wait(_SIGNAL_SECONDS)
            events.append("worker-finished")

    def write() -> None:
        path = notes / "atk-config.json"
        written.append(
            config_shared_migration.update_shared_settings(path, lambda current: current | {"write_model": _REMOTE_VALUE})
        )
        events.append("write-finished")

    holder = threading.Thread(target=worker)
    writer = threading.Thread(target=write)
    holder.start()
    assert held.wait(_SIGNAL_SECONDS)
    before = (_shared(remote), git_repository.git_output(notes, "rev-parse", "HEAD"))
    writer.start()
    try:
        assert contended.wait(_SIGNAL_SECONDS), "共有設定の書き込みがworkerとの排他を取りに来なかった"
        assert writer.is_alive() and not events
        assert (_shared(remote), git_repository.git_output(notes, "rev-parse", "HEAD")) == before
    finally:
        release.set()
        holder.join(_SIGNAL_SECONDS)
        writer.join(_SIGNAL_SECONDS)
    assert events == ["worker-finished", "write-finished"]
    assert written == [True]
    assert _shared(remote)["write_model"] == _REMOTE_VALUE


def test_account_setting_saved_from_a_stale_clone_keeps_other_hosts_values(clones) -> None:
    """別の端末の保存を取り込む前に保存しても、その端末が保存した値を古い表で戻さない。  pyfltr: allow-comment"""
    remote, notes, other = clones
    _push_from_other(other, {"account_settings": json.dumps({"claude:key-b": {"claude_worker_quota_guard": "false"}})})
    assert "account_settings" not in json.loads((notes / "atk-config.json").read_text(encoding="utf-8"))
    config_accounts.update_account_setting("claude:key-a", "claude_worker_quota_margin_percent", "20")
    config_accounts.update_account_setting("claude:key-b", "claude_worker_quota_margin_percent", "30")
    assert json.loads(_shared(remote)["account_settings"]) == {
        "claude:key-a": {"claude_worker_quota_margin_percent": "20"},
        "claude:key-b": {"claude_worker_quota_guard": "false", "claude_worker_quota_margin_percent": "30"},
    }


def test_engine_order_from_a_stale_clone_reorders_other_hosts_models(clones) -> None:
    """エンジン順の切り替えは、別の端末が先に保存した工程別モデルを並べ替え、古い値へ戻さない。  pyfltr: allow-comment"""
    remote, _, other = clones
    _push_from_other(other, {"review_model": _REMOTE_VALUE})
    name = next(iter(config_settings.ENGINE_ORDERS))
    config_module.update_settings({"action": "engine-order", "engine_order": name})
    expected = config_settings.engine_order_models(name, {"review_model": _REMOTE_VALUE})["review_model"]
    assert _shared(remote)["review_model"] == expected == _REMOTE_VALUE
