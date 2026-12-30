from __future__ import annotations

import json
import pathlib
from collections.abc import Callable
from typing import Literal

import pydantic
import pytest

from agent_toolkit._atk import (
    codex_provider_check,
    config_local_migration,
    config_repositories,
    config_repositories_cli,
    config_repository_readers,
    config_repository_schema,
    config_resolution,
    config_screen,
    config_settings,
    config_shared_migration,
    detached_commit,
    environment,
    publisher,
)
from agent_toolkit._atk.wi import background_sync, sync
from agent_toolkit._common import agents_generation_index, next_action, state_paths, usage_settings
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main
from agent_toolkit._testing.user_directories import replace_user_directories

__all__ = ["_isolate_platformdirs"]


class _Hosts:
    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, names=("a", "b")) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(agents_generation_index, "generation_process_liveness", lambda process: process == "test-service")
        remote = git.init_bare_repository(tmp_path / "notes.git")
        seed = git.init_repository(tmp_path / "seed", initial_branch="main", origin=str(remote), files={".gitkeep": ""})
        git.commit_all(seed, "initialize")
        git.run_git(seed, "push", "-u", "origin", "main")
        self.notes = {}
        for name in names:
            clone = tmp_path / f"notes-{name}"
            git.run_git(tmp_path, "clone", str(remote), str(clone))
            git.run_git(clone, "config", "user.name", name)
            git.run_git(clone, "config", "user.email", f"{name}@example.invalid")
            self.notes[name] = clone

    def use(self, name: str, *, pull: bool = True, compatible_acceptor: bool = True) -> pathlib.Path:
        root = self.tmp_path / f"host-{name}"
        replace_user_directories(self.monkeypatch, config=root / "config", state=root / "state")
        self.monkeypatch.setattr(state_paths, "state_dir", lambda **_kwargs: root / "state")
        self.monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(self.notes[name]))
        if compatible_acceptor:
            with agents_generation_index.locked_index(root / "state" / "services" / "agents-server") as data:
                data["current"] = "compatible"
                data["generations"]["compatible"] = {
                    "generation": "compatible",
                    "version": "2.311.2",
                    "root": str(root / "plugin"),
                    "ready": True,
                    "process": "test-service",
                    "epoch": 1,
                }
                data["next_epoch"] = 2
        if pull:
            git.run_git(self.notes[name], "pull", "--ff-only")
        return root

    def local(self, name: str) -> dict[str, str]:
        path = self.tmp_path / f"host-{name}" / "config" / config_settings.CONFIG_FILENAME
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def write_local(self, name: str, values: dict[str, str]) -> None:
        path = self.tmp_path / f"host-{name}" / "config" / config_settings.CONFIG_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(values), encoding="utf-8")


@pytest.fixture(name="hosts")
def _hosts(tmp_path, monkeypatch) -> _Hosts:
    return _Hosts(tmp_path, monkeypatch)


def _clone(tmp_path: pathlib.Path, name: str, origin: str) -> pathlib.Path:
    return git.init_repository(tmp_path / name, origin=origin)


def test_every_mutable_key_has_one_storage() -> None:
    keys = set(config_settings.MUTABLE_KEY_DEFAULTS) | set(config_settings.MODEL_DEFAULTS)
    groups = [
        config_settings.SHARED_SETTING_KEYS,
        set(config_settings.HOST_SETTING_REASONS),
        config_settings.SPLIT_SETTING_KEYS,
    ]
    assert set().union(*groups) == keys
    assert sum(len(group) for group in groups) == len(keys)
    assert all(config_settings.HOST_SETTING_REASONS.values())
    assert {"claude_code_mode"} <= config_settings.SHARED_SETTING_KEYS
    assert {
        "claude_credits_env",
        "claude_payg_env",
        "x_api_env",
        "codex_payg_provider",
        "claude_payg_weekly_budget_usd",
        "codex_payg_weekly_budget_usd",
    } <= set(config_settings.HOST_SETTING_REASONS)


def test_every_repository_attribute_has_one_storage() -> None:
    host = set(config_repositories.HOST_ATTRIBUTES)
    shared = set(config_repositories.SHARED_ATTRIBUTES)
    assert host == {"path", "process_loop"}
    sidecar = {"short_name"}
    assert len(host | shared | sidecar) == len(host) + len(shared) + len(sidecar)
    assert host | shared | sidecar == config_repository_schema.RepositoryAttributes.model_fields.keys()
    units = [field for unit in config_repositories.SHARED_UNITS for field in unit]
    assert set(units) == shared and len(units) == len(shared)


def test_settings_reach_other_clone_but_host_values_stay(hosts, capsys):
    hosts.use("a")
    assert _main(hosts.tmp_path, "config", "set", "claude_code_mode", "false") == 0
    assert _main(hosts.tmp_path, "config", "set", "codex_payg_provider", "my-payg") == 0
    assert _main(hosts.tmp_path, "config", "set", "serve_port", "30001") == 0
    assert _main(hosts.tmp_path, "config", "set", "weekly_research_auto_start", "true") == 0
    assert _main(hosts.tmp_path, "config", "set", "x_api_env", "X_BEARER_TOKEN=fixture-x") == 0
    assert _main(hosts.tmp_path, "config", "set", "agents_concurrency", "3") == 0
    hosts.use("b")
    capsys.readouterr()
    assert (
        _main(hosts.tmp_path, "config", "get", "codex_payg_provider", "serve_port", "weekly_research_auto_start", "x_api_env")
        == 0
    )
    shown = capsys.readouterr().out.splitlines()
    assert shown[0] == ""
    assert shown[1] == str(config_settings.serve_default_port())
    assert shown[2:] == ["true", ""]
    assert hosts.local("b") == {}


def test_clear_removes_shared_and_leftover_host_values_for_every_clone(hosts, capsys):
    hosts.use("a")
    assert _main(hosts.tmp_path, "config", "set", "claude_code_mode", "false") == 0
    hosts.write_local("a", {"claude_code_mode": "false", "serve_port": "30001"})
    assert _main(hosts.tmp_path, "config", "set", "claude_code_mode", "--clear") == 0
    shared = json.loads((hosts.notes["a"] / config_settings.SHARED_SETTINGS_FILENAME).read_text(encoding="utf-8"))
    assert "claude_code_mode" not in shared
    assert hosts.local("a") == {"serve_port": "30001"}
    hosts.use("b")
    capsys.readouterr()
    assert _main(hosts.tmp_path, "config", "get", "claude_code_mode") == 0
    assert capsys.readouterr().out == config_settings.MUTABLE_KEY_DEFAULTS["claude_code_mode"] + "\n"


def test_broken_host_settings_fail_every_default_restore_without_touching_shared_values(hosts, capsys):
    hosts.use("a")
    assert _main(hosts.tmp_path, "config", "set", "claude_code_mode", "false") == 0
    shared_path = hosts.notes["a"] / config_settings.SHARED_SETTINGS_FILENAME
    shared_before = shared_path.read_text(encoding="utf-8")
    head_before = git.run_git(hosts.notes["a"], "rev-parse", "HEAD").stdout
    local_path = hosts.tmp_path / "host-a" / "config" / config_settings.CONFIG_FILENAME
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_text("{broken", encoding="utf-8")
    default = config_settings.MUTABLE_KEY_DEFAULTS["claude_code_mode"]
    assert _main(hosts.tmp_path, "config", "set", "claude_code_mode", "--clear") == 2
    assert _main(hosts.tmp_path, "config", "set", "claude_code_mode", default) == 2
    with pytest.raises(next_action.ActionableError, match="設定ファイル"):
        config_screen.update_settings({"action": "clear", "key": "claude_code_mode"})
    assert shared_path.read_text(encoding="utf-8") == shared_before
    assert git.run_git(hosts.notes["a"], "rev-parse", "HEAD").stdout == head_before
    assert local_path.read_text(encoding="utf-8") == "{broken"
    hosts.use("b")
    capsys.readouterr()
    assert _main(hosts.tmp_path, "config", "get", "claude_code_mode") == 0
    assert capsys.readouterr().out == "false\n"


def test_show_does_not_contact_remote(hosts, monkeypatch):
    hosts.use("a")
    run_git = sync.run_git

    def offline(args, *positional, **kwargs):
        assert args[0] not in {"fetch", "push", "pull", "ls-remote"}
        return run_git(args, *positional, **kwargs)

    monkeypatch.setattr(sync, "run_git", offline)
    assert _main(hosts.tmp_path, "config", "show") == 0


def test_repository_is_linked_with_one_command(hosts):
    hosts.use("a")
    clone_a = _clone(hosts.tmp_path, "proj-a", "https://example.test/team/proj.git")
    clone_b = _clone(hosts.tmp_path, "proj-b", "https://example.test/team/proj.git")
    other_b = _clone(hosts.tmp_path, "other-b", "https://example.test/team/other.git")
    repo = "example.test/team/proj"
    assert (
        _main(hosts.tmp_path, "config", "repos", "add", repo, "--edit", "allow", "--path", str(clone_a), "--process-loop") == 0
    )
    assert json.loads(hosts.local("a")["repositories"]) == {repo: {"path": str(clone_a.resolve()), "process_loop": True}}

    hosts.use("b")
    assert config_settings.repository_settings()[repo]["edit"] == "allow"
    assert not config_settings.resolve_configured_repositories()
    assert _main(hosts.tmp_path, "config", "repos", "set", repo, "--path", str(other_b)) == 2
    assert _main(hosts.tmp_path, "config", "repos", "set", repo, "--path", str(clone_b)) == 0
    assert not config_settings.resolve_configured_repositories()
    assert _main(hosts.tmp_path, "config", "repos", "set", repo, "--process-loop") == 0
    assert [item.worktree for item in config_settings.resolve_configured_repositories()] == [clone_b.resolve()]

    hosts.use("a")
    assert [item.worktree for item in config_settings.resolve_configured_repositories()] == [clone_a.resolve()]
    assert _main(hosts.tmp_path, "config", "repos", "set", repo, "--edit", "awi") == 0
    hosts.use("b")
    item = config_settings.repository_settings(check_paths=False)[repo]
    assert item["edit"] == "awi" and item["path"] == str(clone_b.resolve())


def test_remote_repository_short_name_has_its_own_shared_storage(hosts) -> None:
    hosts.use("a")
    repo = "example.test/team/short-name"
    notes_config = hosts.notes["a"] / "atk-config.json"
    assert _main(hosts.tmp_path, "config", "repos", "add", repo, "--edit", "allow") == 0
    assert _main(hosts.tmp_path, "config", "repos", "set", repo, "--short-name", "運用") == 0
    shared_repos = json.loads(config_settings.load_shared_settings(notes_config)["repositories"])
    local_repos = json.loads(hosts.local("a").get("repositories", "{}"))
    assert "short_name" not in shared_repos[repo]
    assert "short_name" not in local_repos.get(repo, {})
    sidecar = config_repositories.shared_short_name_path(notes_config, repo)
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {"name": "運用"}
    hosts.use("b")
    assert config_settings.repository_settings()[repo]["short_name"] == "運用"


@pytest.mark.parametrize(
    "values",
    [
        {"overrides": {"edit": "deny"}},
        {"overrides": {"edit": "deny"}, "process_loop": True},
        {"edit": "deny", "platforms": ["windows"], "process_loop": False},
    ],
)
def test_repository_path_recovers_while_a_legacy_reader_is_in_use(hosts, monkeypatch, values):
    repo = "example.test/team/proj"
    clone = _clone(hosts.tmp_path, "correct-checkout", "https://example.test/team/proj.git")
    wrong = _clone(hosts.tmp_path, "wrong-checkout", "https://example.test/team/other.git")
    hosts.use("a")
    assert _main(hosts.tmp_path, "config", "repos", "add", repo, "--edit", "allow") == 0
    root = hosts.use("b", compatible_acceptor=False)
    monkeypatch.setattr(config_repository_readers, "_prepare", lambda: config_repository_readers._ReaderReadiness.LEGACY_IN_USE)
    shared = hosts.notes["b"] / config_settings.SHARED_SETTINGS_FILENAME
    shared_before = shared.read_bytes()
    registered = {**values, "path": str(hosts.tmp_path / "deleted-checkout")}
    hosts.write_local("b", {"repositories": json.dumps({repo: registered})})
    config_set = {"action": "repo", "operation": "set", "repo": repo}
    with pytest.raises(ValueError, match="同じorigin"):
        config_screen.update_settings({**config_set, "path": str(wrong)})
    assert _main(hosts.tmp_path, "config", "repos", "set", repo, "--path", str(wrong)) == 2
    assert json.loads(hosts.local("b")["repositories"]) == {repo: registered}

    assert _main(hosts.tmp_path, "config", "repos", "set", repo, "--path", str(clone)) == 0
    assert json.loads(hosts.local("b")["repositories"]) == {repo: {**values, "path": str(clone.resolve())}}
    second = _clone(hosts.tmp_path, "another-checkout", "https://example.test/team/proj.git")
    config_screen.update_settings({**config_set, "path": str(second)})
    expected = {repo: {**values, "path": str(second.resolve())}}
    assert json.loads(hosts.local("b")["repositories"]) == expected
    assert not (root / "state" / "services").exists()

    assert _main(hosts.tmp_path, "config", "repos", "set", repo, "--path", str(clone), "--edit", "awi") == 2
    assert _main(hosts.tmp_path, "config", "repos", "set", repo, "--path", str(clone), "--short-name", "Display") == 2
    assert not config_repositories.shared_short_name_path(shared, repo).exists()
    assert shared.read_bytes() == shared_before
    assert json.loads(hosts.local("b")["repositories"]) == expected


def test_local_only_repository_stays_on_host(hosts):
    hosts.use("a")
    local = git.init_repository(hosts.tmp_path / "no-origin")
    assert _main(hosts.tmp_path, "config", "repos", "add", str(local), "--edit", "allow") == 0
    assert "repositories" not in config_settings.load_shared_settings(hosts.notes["a"] / "atk-config.json")
    hosts.use("b")
    assert config_settings.repository_settings(check_paths=False) == {}


@pytest.mark.parametrize(
    ("toml", "providers", "states"),
    [
        ('[model_providers.my-payg]\nname = "x"\n', {"codex_payg_provider": "my-payg"}, []),
        ("", {"codex_payg_provider": "my-payg"}, ["undefined"]),
        ("", {"codex_payg_provider": "openai"}, []),
        ("", {"codex_payg_provider": ""}, []),
        ("not toml = [", {"codex_payg_provider": "my-payg"}, ["unchecked"]),
        ("", {"codex_credits_provider": "openai"}, ["conflict"]),
        ("", {"codex_credits_provider": "openai", "codex_payg_provider": "openai"}, ["conflict", "conflict"]),
    ],
)
def test_provider_warnings_only_for_unusable_ids(tmp_path, toml, providers, states):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text(toml, encoding="utf-8")
    warnings = codex_provider_check.provider_warnings(providers, {"CODEX_HOME": str(home)})
    assert [warning["state"] for warning in warnings] == states
    assert all(warning["key"] in warning["message"] for warning in warnings)


def test_shared_repository_file_rejects_paths(tmp_path):
    with pytest.raises(ValueError, match="path"):
        config_repositories.parse_shared(json.dumps({"example.test/team/proj": {"edit": "allow", "path": str(tmp_path)}}))


@pytest.mark.parametrize("state", ["synced", "failed"])
def test_shared_values_show_last_fetch_and_sync_failure(hosts, capsys, state):
    hosts.use("a")
    _, status = background_sync._files(hosts.notes["a"])
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text(json.dumps({"state": state, "at": 1.0, "last_fetch": 1.0, "reason": "以前の診断"}), encoding="utf-8")
    capsys.readouterr()
    assert _main(hosts.tmp_path, "config", "get", "execute_model") == 0
    err = capsys.readouterr().err
    assert "共有設定の最終取得: " in err
    assert ("以前の診断" in err) == (state == "failed")
    assert _main(hosts.tmp_path, "config", "list") == 0
    assert "共有設定の最終取得: " in capsys.readouterr().err
    assert _main(hosts.tmp_path, "config", "get", "private_notes") == 0
    assert "共有設定の最終取得" not in capsys.readouterr().err


def _repos(hosts: _Hosts, capsys: pytest.CaptureFixture[str]) -> tuple[dict, str]:
    capsys.readouterr()
    assert _main(hosts.tmp_path, "config", "repos", "list", "--json") == 0
    captured = capsys.readouterr()
    return json.loads(captured.out), captured.err


def _common(repositories: dict) -> dict:
    return {
        repo: {key: value for key, value in item.items() if key not in config_repositories.HOST_ATTRIBUTES}
        for repo, item in repositories.items()
    }


def test_local_common_values_move_to_shared_on_next_run(hosts, capsys):
    hosts.use("a")
    assert _main(hosts.tmp_path, "config", "repos", "add", "example.test/team/kept", "--edit", "allow") == 0
    hosts.use("b")
    no_origin = git.init_repository(hosts.tmp_path / "no-origin")
    kept_clone = str(hosts.tmp_path / "kept-clone")
    hosts.write_local(
        "b",
        {
            "repositories": json.dumps(
                {
                    "example.test/team/kept": {
                        "edit": "deny",
                        "platforms": ["windows"],
                        "path": kept_clone,
                        "process_loop": True,
                    },
                    "example.test/team/added": {"edit": "awi", "process_loop": False},
                    "example.test/team/removed": {"path": str(hosts.tmp_path / "removed-clone"), "process_loop": False},
                    str(no_origin): {"edit": "allow", "process_loop": False},
                }
            ),
            "review_model": "claude:sonnet/medium",
        },
    )
    shown_b, err = _repos(hosts, capsys)
    assert "example.test/team/kept" in err and "共有の値" in err
    assert "example.test/team/removed" in err and "共有設定で削除済み" in err
    assert "review_model" not in err
    local = json.loads(hosts.local("b")["repositories"])
    assert local["example.test/team/kept"] == {"path": kept_clone, "process_loop": True}
    assert set(local["example.test/team/added"]) <= set(config_repositories.HOST_ATTRIBUTES)
    assert "example.test/team/removed" not in local
    assert local[str(no_origin)]["edit"] == "allow"
    assert "review_model" not in hosts.local("b")
    assert config_settings.repository_scopes() == {
        "example.test/team/kept": "shared",
        "example.test/team/added": "shared",
        config_repositories.identifier(str(no_origin))[0]: "no-origin",
    }
    assert config_screen.settings_snapshot(hosts.tmp_path)["migration_notices"]
    config_repositories_cli._print_repositories(shown_b, {}, config_local_migration.notices())
    printed = capsys.readouterr().out
    assert "\n  共有設定への移行: " in printed and "共有の値" in printed
    assert _repos(hosts, capsys)[1] == ""

    hosts.use("a")
    shown_a, _ = _repos(hosts, capsys)
    assert _common(shown_a) == {repo: _common(shown_b)[repo] for repo in shown_a}
    assert set(shown_a) == {"example.test/team/kept", "example.test/team/added"}
    assert shown_a["example.test/team/kept"]["edit"] == "allow"
    assert shown_a["example.test/team/added"]["edit"] == "awi"
    assert config_resolution.stage_model_candidates("review") == (
        "claude:sonnet/medium,agy:gemini-helium/medium,agy:claude-sonnet-5-5/medium",
        "initial",
    )


def test_failed_migration_keeps_local_values_and_runs_with_shared_values(hosts, capsys, monkeypatch):
    hosts.use("a")
    assert _main(hosts.tmp_path, "config", "repos", "add", "example.test/team/kept", "--edit", "allow") == 0
    hosts.use("b")
    stored = {
        "repositories": json.dumps(
            {
                "example.test/team/kept": {"edit": "deny", "process_loop": False},
                "example.test/team/pending": {"edit": "awi", "process_loop": False},
            }
        )
    }
    hosts.write_local("b", stored)

    def unreachable(*_args, **_kwargs):
        raise next_action.ActionableError("同期先へ届かない", next_action="接続を確かめる")

    update_shared_settings = config_shared_migration.update_shared_settings
    monkeypatch.setattr(config_shared_migration, "update_shared_settings", unreachable)
    shown, err = _repos(hosts, capsys)
    assert "共有設定へ移せなかった: 同期先へ届かない" in err and "10分後以降のatkの実行で再び移す" in err
    assert hosts.local("b") == stored
    assert shown["example.test/team/kept"]["edit"] == "allow"
    assert shown["example.test/team/pending"]["edit"] == "awi"
    assert config_settings.repository_settings(check_paths=False)["example.test/team/kept"]["edit"] == "allow"
    assert config_settings.repository_scopes()["example.test/team/pending"] == "pending"

    monkeypatch.setattr(config_shared_migration, "update_shared_settings", update_shared_settings)
    _repos(hosts, capsys)
    assert hosts.local("b") == stored
    state_file = config_local_migration._state_path()
    state = json.loads(state_file.read_text(encoding="utf-8"))
    state_file.write_text(
        json.dumps({**state, "failed_at": state["failed_at"] - config_local_migration._RETRY_SECONDS}), encoding="utf-8"
    )
    _repos(hosts, capsys)
    assert json.loads(hosts.local("b")["repositories"])["example.test/team/pending"] == {"process_loop": False}


def test_hosts_migrating_the_same_repository_keep_one_value(hosts, capsys):
    repo = "example.test/team/both"
    for name, edit in (("a", "allow"), ("b", "deny")):
        hosts.write_local(name, {"repositories": json.dumps({repo: {"edit": edit, "process_loop": False}})})
    hosts.use("a")
    assert _repos(hosts, capsys)[0][repo]["edit"] == "allow"
    hosts.use("b", pull=False)
    shown, err = _repos(hosts, capsys)
    assert shown[repo]["edit"] == "allow"
    assert repo in err and "共有の値" in err
    assert json.loads(hosts.local("b")["repositories"]) == {repo: {"process_loop": False}}


@pytest.fixture(name="local_notes")
def _local_notes(tmp_path, monkeypatch) -> pathlib.Path:
    notes = git.init_repository(tmp_path / "notes", files={".gitkeep": ""}, commit_message="initialize")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    return notes


def test_default_without_shared_file(tmp_path, local_notes, capsys):
    key = "session_review_auto_start"
    head = git.git_output(local_notes, "rev-parse", "HEAD")
    for argument in ("true", "--clear"):
        assert _main(tmp_path, "config", "set", key, argument) == 0
        assert capsys.readouterr().out.startswith("成功: ")
        assert _main(tmp_path, "config", "get", key) == 0
        assert capsys.readouterr().out == "true\n"
    assert not (local_notes / config_settings.SHARED_SETTINGS_FILENAME).exists()
    assert git.git_output(local_notes, "rev-parse", "HEAD") == head


def test_saving_preserves_unknown_shared_keys(tmp_path, local_notes, capsys, monkeypatch):
    key = "session_review_auto_start"
    path = local_notes / config_settings.SHARED_SETTINGS_FILENAME
    future = {
        "future_setting": "kept",
        "number": 7,
        "object": {"enabled": True},
        "array": [None, 3],
        "claude_code_mode": "automatic",
        "agents_concurrency": "7",
        "execute_models": "future:engine",
    }
    saved = {key: "false", **future}
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert _main(tmp_path, "config", "set", key, "false") == 2
    assert json.loads(path.read_text(encoding="utf-8")) == saved
    git.commit_all(local_notes, "newer settings")
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", key, "claude_code_mode", "agents_concurrency") == 0
    assert capsys.readouterr().out.splitlines() == ["false", "true", "1.5x"]
    head = git.git_output(local_notes, "rev-parse", "HEAD")
    assert _main(tmp_path, "config", "set", key, "false") == 0
    assert git.git_output(local_notes, "rev-parse", "HEAD") == head
    assert not git.git_output(local_notes, "status", "--porcelain")
    assert _main(tmp_path, "config", "set", key, "--clear") == 0
    assert json.loads(path.read_text(encoding="utf-8")) == future
    assert _main(tmp_path, "config", "set", key, "false") == 0
    assert json.loads(git.git_output(local_notes, "show", f"HEAD:{path.name}")) == saved
    assert config_settings.load_shared_settings(path) == {key: "false"}
    assert _main(tmp_path, "config", "set", "claude_code_mode", "automatic") == 2
    with monkeypatch.context() as newer:
        newer.setitem(config_settings.SETTING_CHOICES, "claude_code_mode", ("true", "false", "automatic"))
        newer.setattr(config_settings, "SHARED_FILE_KEYS", config_settings.SHARED_FILE_KEYS | {"agents_concurrency"})
        reread = config_settings.load_shared_settings(path)
        assert reread == {key: "false", "claude_code_mode": "automatic", "agents_concurrency": "7"}
    assert _main(tmp_path, "config", "set", "claude_code_mode", "--clear") == 0
    assert "claude_code_mode" not in json.loads(path.read_text(encoding="utf-8"))


def test_new_shared_repository_attributes_survive_settings_and_repository_edits(hosts, capsys):
    hosts.use("a")
    repo = "example.test/team/project"
    attributes = {"edit": "deny", "future": {"nested": [1, True]}}
    path = hosts.notes["a"] / config_settings.SHARED_SETTINGS_FILENAME
    table = json.dumps({repo: attributes})
    path.write_text(json.dumps({"repositories": table, "claude_code_mode": "false"}), encoding="utf-8")
    git.commit_all(hosts.notes["a"], "new repository attribute")
    assert _get(hosts, capsys, "claude_code_mode")[0] == ["false"]
    item = config_settings.repository_settings()[repo]
    assert item["edit"] == "deny" and "future" not in item
    assert _main(hosts.tmp_path, "config", "set", "session_review_auto_start", "false") == 0
    assert json.loads(path.read_text(encoding="utf-8"))["repositories"] == table
    assert _main(hosts.tmp_path, "config", "repos", "set", repo, "--edit", "awi") == 0
    hosts.use("b")
    saved = json.loads((hosts.notes["b"] / path.name).read_text(encoding="utf-8"))
    assert saved["session_review_auto_start"] == "false"
    updated = json.loads(saved["repositories"])[repo]
    assert updated["edit"] == "awi" and updated["future"] == attributes["future"]


def test_new_repository_choices_stay_denied_and_survive_other_edits(hosts, capsys, monkeypatch):
    new_attributes = pydantic.create_model(
        "NewAttributes",
        __base__=config_repository_schema.RepositoryAttributes,
        edit=(Literal["allow", "awi", "deny", "future"], ...),
        platforms=(list[Literal["linux", "windows", "macos"]], ["linux", "windows"]),
    )

    first = "example.test/team/first"
    second = "example.test/team/second"
    third = "example.test/team/third"
    hosts.use("a")
    with monkeypatch.context() as newer:
        newer.setattr(config_repository_schema, "RepositoryAttributes", new_attributes)
        assert _main(hosts.tmp_path, "config", "repos", "add", first, "--edit", "deny", "--platforms", "macos") == 0
        config_screen.update_settings({"action": "repo", "operation": "add", "repo": second, "edit": "future"})
        original = config_settings.repository_settings()

    hosts.use("b")
    local = {first: {"process_loop": True}, second: {"edit": "allow"}}
    hosts.write_local("b", {"repositories": json.dumps(local)})
    assert _get(hosts, capsys, "session_review_auto_start")[0] == ["true"]
    assert _main(hosts.tmp_path, "config", "set", "session_review_auto_start", "false") == 0
    effective = config_settings.repository_settings()
    for repo in (first, second):
        assert effective[repo]["edit"] == "deny" and not effective[repo]["process_loop"]
    assert json.loads(hosts.local("b")["repositories"]) == local
    assert _main(hosts.tmp_path, "config", "repos", "set", second, "--edit", "allow") == 2
    assert _main(hosts.tmp_path, "config", "repos", "add", third, "--edit", "allow", "--platforms", "macos") == 2
    with pytest.raises(ValueError, match="edit"):
        config_screen.update_settings({"action": "repo", "operation": "add", "repo": third, "edit": "future"})
    assert _main(hosts.tmp_path, "config", "repos", "add", third, "--edit", "awi") == 0
    assert _main(hosts.tmp_path, "config", "get", "repositories") == 0

    hosts.use("a")
    monkeypatch.setattr(config_repository_schema, "RepositoryAttributes", new_attributes)
    assert _get(hosts, capsys, "session_review_auto_start")[0] == ["false"]
    saved = config_settings.repository_settings()
    assert saved.pop(third)["edit"] == "awi"
    assert saved == original


def test_host_credentials_and_connections_are_not_carried_over(tmp_path, local_notes):
    path = local_notes / config_settings.SHARED_SETTINGS_FILENAME
    path.write_text(
        json.dumps(
            {
                "weekly_research_x_env": "fixture",
                "gemini_api_key": "fixture",
                "remote_hosts": '["other"]',
                "dotfiles_mode": "minimal",
            }
        ),
        encoding="utf-8",
    )
    git.commit_all(local_notes, "host settings")
    assert not config_settings.load_shared_settings(path)
    assert _main(tmp_path, "config", "set", "session_review_auto_start", "false") == 0
    assert json.loads(path.read_text(encoding="utf-8")) == {"session_review_auto_start": "false", "dotfiles_mode": "minimal"}


def test_changed_value_requires_local_commit(tmp_path, local_notes, monkeypatch, capsys):
    monkeypatch.setattr(config_shared_migration, "commit_values", lambda *args, **kwargs: None)
    assert _main(tmp_path, "config", "set", "session_review_auto_start", "false") == 2
    assert "コミット" in capsys.readouterr().err
    assert not (local_notes / config_settings.SHARED_SETTINGS_FILENAME).exists()


def test_repository_without_notes_remote_is_committed_to_notes(tmp_path, monkeypatch, local_notes):
    notes = local_notes
    monkeypatch.setattr(config_repository_readers, "_prepare", lambda: config_repository_readers._ReaderReadiness.READY)
    repo = "example.test/team/offline"
    assert _main(tmp_path, "config", "repos", "add", repo, "--edit", "allow") == 0
    shared = config_settings.load_shared_settings(notes / config_settings.SHARED_SETTINGS_FILENAME)
    assert json.loads(shared["repositories"])[repo]["edit"] == "allow"
    assert not git.run_git(notes, "status", "--porcelain").stdout.strip()
    assert set(json.loads(config_settings.load_config().get("repositories", "{}")).get(repo, {})) <= set(
        config_repositories.HOST_ATTRIBUTES
    )
    assert config_settings.repository_scopes() == {repo: "shared"}


def test_repository_without_private_notes_stays_on_host(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "missing-notes"))
    repo = "example.test/team/alone"
    assert _main(tmp_path, "config", "repos", "add", repo, "--edit", "awi") == 0
    assert json.loads(config_settings.load_config()["repositories"])[repo]["edit"] == "awi"
    assert config_settings.repository_scopes() == {repo: "no-shared"}
    snapshot = config_screen.settings_snapshot(tmp_path)
    assert snapshot["repository_scopes"] == {repo: config_settings.REPOSITORY_SCOPE_LABELS["no-shared"]}


def test_retired_gemini_key_stays_out_of_shared_history(hosts: _Hosts, capsys: pytest.CaptureFixture[str]) -> None:
    home = hosts.use("a")
    hosts.write_local("a", {"gemini_api_key": "dummy-local-only"})
    before = git.run_git(hosts.notes["a"], "rev-parse", "HEAD").stdout
    assert _main(home, "config", "get", "gemini_credits_api_key") == 0
    out, err = capsys.readouterr()
    assert out.strip() == "[REDACTED]"
    assert "dummy-local-only" not in out + err
    assert git.run_git(hosts.notes["a"], "status", "--porcelain").stdout == ""
    assert git.run_git(hosts.notes["a"], "rev-parse", "HEAD").stdout == before
    hosts.use("b")
    assert not config_settings.load_config().get("gemini_credits_api_key")


def test_writing_preference_reaches_other_clone(hosts, capsys):
    candidates = "agy:gemini-4-neon/medium,agy:gemini-helium/medium,claude:opus[1m]/medium,codex:astra/medium"
    assert config_settings.MODEL_DEFAULTS["write_model"] == candidates
    hosts.use("a")
    assert _main(hosts.tmp_path, "config", "set", "write_models", candidates) == 0
    assert "write_models" not in hosts.local("a")
    hosts.use("b")
    capsys.readouterr()
    assert _main(hosts.tmp_path, "config", "get", "write_models") == 0
    assert capsys.readouterr().out.strip() == candidates
    assert {key for key in config_settings.SHARED_SETTING_KEYS if key.endswith("_models")} == set(
        usage_settings.STAGE_MODEL_KEYS
    )


def test_shared_candidates_and_local_temporary_override(tmp_path, monkeypatch, capsys):
    hosts = _Hosts(tmp_path, monkeypatch, ("a", "b", "c"))
    key = "execute_models"
    value = "claude:haiku/low,codex:luna/medium"
    hosts.use("a")
    assert _main(tmp_path, "config", "set", key, value) == 0
    assert _main(tmp_path, "config", "temporary", "set", key, "claude:haiku") == 0
    assert config_resolution.stage_model_candidates("execute") == ("claude:haiku", "temporary")
    for name in ("b", "c"):
        hosts.use(name)
        capsys.readouterr()
        assert _main(tmp_path, "config", "get", key) == 0
        assert capsys.readouterr().out.strip() == value
        assert key not in hosts.local(name)


def test_pending_rebase_defers_stage_model_migration(hosts, capsys, monkeypatch):
    hosts.use("a")
    stored = {"execute_models": "claude:opus/medium,codex:gpt-6.3-astra/medium"}
    hosts.write_local("a", stored)

    def refuse(*_args, **_kwargs):
        raise config_shared_migration.git_sync.RebaseInProgressError("リベース中", hosts.tmp_path)

    monkeypatch.setattr(config_shared_migration.git_sync, "sharing", lambda _: None)
    monkeypatch.setattr(sync, "ensure_mutation_allowed", refuse)
    assert _main(hosts.tmp_path, "config", "get", "execute_models") == 0
    out, err = capsys.readouterr()
    assert stored["execute_models"] in out
    assert "共有設定へ移せなかった: リベース中" in err
    assert hosts.local("a") == stored


def test_publisher_shared_cli(hosts, monkeypatch, capsys):
    hosts.use("a")
    repo = "example.org/team/repo"
    cli = (hosts.tmp_path, "config", "repos")
    assert _main(*cli, "add", repo, "--edit", "allow") == 0
    before = config_settings.repository_settings(check_paths=False)
    monkeypatch.setattr(environment, "is_agent_environment", lambda: True)
    args = (*cli, "set", repo, "--publisher", "here")
    assert _main(*args) == 2
    assert publisher.get_publisher(repo) is None
    assert _main(*args, "--user-instruction") == 0
    hosts.use("b")
    assert config_settings.repository_settings(check_paths=False) == before
    assert publisher.get_publisher(repo) == publisher.here()
    capsys.readouterr()
    assert _main(*cli, "list", "--json") == 0
    assert json.loads(capsys.readouterr().out)[repo]["publisher"]["system"] == publisher.here().system


def test_publisher_race(hosts, monkeypatch):
    hosts.use("a")
    repo = "example.org/team/repo"
    winner = publisher.Publisher("pc", "test", "Windows")
    loser = publisher.Publisher("pc", "test", "Linux")
    create = detached_commit.create

    def compete(notes, parent, changes, message):
        ((tracked, content),) = changes.items()
        other = hosts.notes["b"]
        commit = create(other, parent, {tracked: content.replace(b"Linux", b"Windows")}, message)
        git.run_git(other, "push", "origin", f"{commit}:refs/heads/main")
        return create(notes, parent, changes, message)

    monkeypatch.setattr(detached_commit, "create", compete)
    monkeypatch.setattr(publisher, "here", lambda: loser)
    assert publisher.claim_publisher(repo) == winner
    assert publisher.get_publisher(repo) == winner
    hosts.use("b")
    assert publisher.claim_publisher(repo) == winner


def test_publisher_remote_identity(monkeypatch):
    from agent_toolkit._atk.loop_state import place_status  # noqa: PLC0415

    states = [place_status.RemoteState("ssh", "user@pc", "running", "Windows")]
    monkeypatch.setattr(place_status, "remote_states", lambda: states)
    assert publisher._destination("user@pc") == publisher.Publisher("pc", "user", "Windows")
    states.append(place_status.RemoteState("ssh2", "user@pc", "stopped", "Linux"))
    with pytest.raises(ValueError, match="--publisher here"):
        publisher._destination("user@pc")
    states[:] = [place_status.RemoteState("user@pc", "user@pc", "unanswered")]
    with pytest.raises(ValueError, match="--publisher here"):
        publisher._destination("user@pc")


_META = "weekly_meta_auto_start"
_RESEARCH = "weekly_research_auto_start"
_ARCHITECTURE = "weekly_architecture_auto_start"


def _places(hosts: _Hosts, publishing: str | None) -> Callable[[str], None]:
    if publishing is not None:
        notes = hosts.notes["a"]
        path = notes / "atk-repository-publishers" / "00.json"
        git.run_git(notes, "pull", "--ff-only")
        path.parent.mkdir()
        path.write_text(json.dumps({"host": publishing, "user": "test", "system": "Linux"}), encoding="utf-8")
        git.commit_all(notes, "publisher")
        git.run_git(notes, "push")

    def use(name: str) -> None:
        hosts.use(name)
        hosts.monkeypatch.setattr(publisher, "here", lambda: publisher.Publisher(name, "test", "Linux"))

    return use


def _get(hosts: _Hosts, capsys: pytest.CaptureFixture[str], *keys: str) -> tuple[list[str], str]:
    capsys.readouterr()
    assert _main(hosts.tmp_path, "config", "get", *keys) == 0
    out, err = capsys.readouterr()
    return out.splitlines(), err


def _old_version_saves(hosts: _Hosts, name: str) -> None:
    notes = hosts.notes[name]
    git.run_git(notes, "pull", "--ff-only")
    path = notes / config_settings.SHARED_SETTINGS_FILENAME
    values = json.loads(path.read_text(encoding="utf-8"))
    kept = {key: value for key, value in values.items() if not key.startswith("weekly_")}
    path.write_text(json.dumps(kept | {"claude_code_mode": "false"}), encoding="utf-8")
    git.commit_all(notes, "old version")
    git.run_git(notes, "push")


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")], ids=["publishing-first", "other-first"])
def test_weekly_settings_take_the_publishing_places_values_in_any_update_order(hosts, capsys, order):
    use = _places(hosts, "a")
    hosts.write_local("a", {_RESEARCH: "true", "weekly_research_x_env": "X_BEARER_TOKEN=fixture-x"})
    hosts.write_local("b", {_RESEARCH: "false", _ARCHITECTURE: "true"})
    for name in order:
        use(name)
        _get(hosts, capsys, _RESEARCH)
    use("a")
    assert _get(hosts, capsys, _RESEARCH, _ARCHITECTURE, "x_api_env")[0] == ["true", "false", "X_BEARER_TOKEN=[REDACTED]"]
    use("b")
    assert _get(hosts, capsys, _RESEARCH, _ARCHITECTURE, "x_api_env")[0] == ["true", "false", ""]
    assert hosts.local("b") == {}


def test_a_dropped_weekly_value_of_another_place_is_reported(hosts, capsys):
    use = _places(hosts, "a")
    hosts.write_local("b", {_ARCHITECTURE: "true"})
    use("b")
    _, err = _get(hosts, capsys, _ARCHITECTURE)
    assert f"{_ARCHITECTURE}: この端末の値 true を使わず、全端末で false を使う" in err


def test_weekly_settings_dropped_by_an_old_version_come_back(hosts, capsys):
    use = _places(hosts, "a")
    hosts.write_local("a", {_RESEARCH: "true", _ARCHITECTURE: "true"})
    use("a")
    _get(hosts, capsys, _RESEARCH)
    use("b")
    assert _main(hosts.tmp_path, "config", "set", _ARCHITECTURE, "false") == 0
    use("a")
    _get(hosts, capsys, _ARCHITECTURE)
    _old_version_saves(hosts, "b")
    use("a")
    assert config_resolution.resolve_mutable_setting(_RESEARCH) == "true"
    assert _get(hosts, capsys, _RESEARCH, _ARCHITECTURE, "claude_code_mode")[0] == ["true", "false", "false"]
    use("b")
    assert _get(hosts, capsys, _RESEARCH, _ARCHITECTURE, "claude_code_mode")[0] == ["true", "false", "false"]


def test_turning_a_weekly_setting_off_elsewhere_is_not_undone_by_the_publishing_place(hosts, capsys):
    use = _places(hosts, "a")
    use("b")
    assert _main(hosts.tmp_path, "config", "set", _RESEARCH, "false") == 0
    hosts.write_local("a", {_RESEARCH: "true"})
    use("a")
    shown, err = _get(hosts, capsys, _RESEARCH)
    assert shown == ["false"] and "共有の値 false を残した" in err
    for value in ("true", "false"):
        use("b")
        assert _main(hosts.tmp_path, "config", "set", _RESEARCH, value) == 0
        use("a")
        assert _get(hosts, capsys, _RESEARCH)[0] == [value]
        assert hosts.local("a") == {_RESEARCH: value}


@pytest.mark.parametrize("weekly_first", ["a", "b"])
def test_unregistered_places_keep_their_own_values_until_one_is_registered(hosts, capsys, weekly_first):
    use = _places(hosts, None)
    hosts.write_local("b", {_META: "false"})
    for name in (weekly_first, "a", "b", "a"):
        use(name)
        assert _get(hosts, capsys, _META)[0] == [{"a": "true", "b": "false"}[name]]
    assert hosts.local("b") == {_META: "false"}
    use = _places(hosts, "a")
    use("b")
    shown, err = _get(hosts, capsys, _META)
    assert shown == ["true"] and "この端末の値 false を使わず" in err


def test_a_single_unregistered_place_keeps_a_weekly_work_off(hosts, capsys):
    use = _places(hosts, None)
    hosts.write_local("a", {_META: "false"})
    use("a")
    assert _get(hosts, capsys, _META)[0] == ["false"]
    use = _places(hosts, "a")
    use("a")
    assert _get(hosts, capsys, _META)[0] == ["false"]
    use("b")
    assert _get(hosts, capsys, _META)[0] == ["false"]


def test_a_value_saved_on_the_publishing_place_survives_an_immediate_old_version_save(hosts, capsys):
    use = _places(hosts, "a")
    hosts.write_local("a", {_RESEARCH: "true"})
    use("a")
    _get(hosts, capsys, _RESEARCH)
    assert _main(hosts.tmp_path, "config", "set", _RESEARCH, "false") == 0
    _old_version_saves(hosts, "b")
    use("a")
    assert _get(hosts, capsys, _RESEARCH)[0] == ["false"]
    use("b")
    assert _get(hosts, capsys, _RESEARCH)[0] == ["false"]


def test_a_waiting_copy_does_not_bring_back_the_value_it_read_before_the_save(hosts, capsys):
    use = _places(hosts, "a")
    hosts.write_local("a", {_RESEARCH: "true"})
    use("a")
    _get(hosts, capsys, _RESEARCH)
    assert _main(hosts.tmp_path, "config", "set", _ARCHITECTURE, "true") == 0
    hosts.write_local("a", {_RESEARCH: "true"})
    lock = config_settings.local_config_lock
    saved = []

    def save_while_waiting(path):
        hosts.monkeypatch.setattr(config_settings, "local_config_lock", lock)
        saved.append(_main(hosts.tmp_path, "config", "set", _RESEARCH, "false"))
        return lock(path)

    hosts.monkeypatch.setattr(config_settings, "local_config_lock", save_while_waiting)
    config_local_migration.migrate()
    assert saved == [0]
    assert hosts.local("a") == {_RESEARCH: "false", _ARCHITECTURE: "true"}


def test_an_unreadable_publisher_moves_no_weekly_value(hosts, capsys):
    use = _places(hosts, "a")
    hosts.write_local("b", {_RESEARCH: "true"})
    use("b")
    (hosts.notes["b"] / "atk-repository-publishers" / "00.json").write_text("{", encoding="utf-8")
    assert _get(hosts, capsys, _RESEARCH)[0] == ["true"]
    assert hosts.local("b") == {_RESEARCH: "true"}
    path = config_settings.shared_storage_path()
    assert path is not None and _RESEARCH not in config_settings.load_shared_settings(path)


def test_values_saved_under_the_old_entra_names_are_kept_in_both_places(hosts, capsys):
    use = _places(hosts, "a")
    path = hosts.notes["a"] / config_settings.SHARED_SETTINGS_FILENAME
    path.write_text(json.dumps({"mail_tenant_id": "tenant", "mail_client_id": "client"}), encoding="utf-8")
    git.commit_all(hosts.notes["a"], "old version")
    git.run_git(hosts.notes["a"], "push")
    hosts.write_local("a", {"mail_certificate_file": "/keys/entra.pem"})
    use("a")
    names = ("entra_tenant_id", "entra_client_id", "entra_certificate_file")
    assert _get(hosts, capsys, *names)[0] == ["tenant", "client", "/keys/entra.pem"]
    assert _main(hosts.tmp_path, "config", "set", "entra_client_id", "changed") == 0
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert {key: value for key, value in saved.items() if key.startswith(("mail_", "entra_"))} == {
        "entra_tenant_id": "tenant",
        "entra_client_id": "changed",
    }
    assert _get(hosts, capsys, *names)[0] == ["tenant", "changed", "/keys/entra.pem"]


@pytest.mark.parametrize("arguments", [("get",), ("set", "X_BEARER_TOKEN=fixture-x")])
def test_the_old_name_of_the_x_credentials_guides_to_the_new_one(tmp_path, capsys, arguments):
    action, *value = arguments
    assert _main(tmp_path, "config", action, "weekly_research_x_env", *value) == 2
    assert "x_api_envへ改名した" in capsys.readouterr().err


def test_the_x_credentials_accept_only_the_name_that_is_read(tmp_path, capsys):
    assert _main(tmp_path, "config", "set", "x_api_env", "BEARER_TOKEN=fixture-wrong") == 2
    error = capsys.readouterr().err
    assert "使える名前はX_BEARER_TOKENだけ" in error and "fixture-wrong" not in error
    with pytest.raises(ValueError, match="X_BEARER_TOKEN"):
        config_screen.update_settings({"action": "set", "key": "x_api_env", "value": "BEARER_TOKEN=fixture-wrong"})
    assert _main(tmp_path, "config", "set", "claude_payg_env", "CUSTOM_NAME=kept") == 0
    assert _main(tmp_path, "config", "set", "x_api_env", "X_BEARER_TOKEN=fixture-x") == 0
