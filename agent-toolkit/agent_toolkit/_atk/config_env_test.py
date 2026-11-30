import json
import os
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit._atk import claude_connection, config, config_env, config_migration, config_settings, research_sources
from agent_toolkit._atk.config_sharing_test import _Hosts
from agent_toolkit._atk.serve import config as serve_config
from agent_toolkit._atk.wi import sync
from agent_toolkit._common import env_values, runtime_environment
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.config_support import _main


@pytest.mark.windows
@pytest.mark.parametrize("key", ["claude_credits_env_file", "claude_payg_env_file", "weekly_research_x_env_file"])
@pytest.mark.parametrize("source_kind", ["saved", "environment"])
@pytest.mark.parametrize("target_kind", ["absent", "same", "different", "source-missing", "source-missing-target"])
def test_legacy_paths_import_or_diagnose_without_losing_auth(tmp_path, monkeypatch, key, source_kind, target_kind):
    root = config_settings.config_dir()
    root.mkdir(parents=True, exist_ok=True)
    filename = config_settings.RETIRED_FIXED_KEYS[key]
    target = root / filename
    source = tmp_path / "認証 with spaces.env"
    text = "ANTHROPIC_API_KEY=fixture-api\nANTHROPIC_BASE_URL=https://example.invalid\nX_BEARER_TOKEN=fixture-x"
    if not target_kind.startswith("source-missing"):
        source.write_text(text, encoding="utf-8")
    if target_kind in {"same", "different", "source-missing-target"}:
        target.write_text("ANTHROPIC_API_KEY=other" if target_kind == "different" else text, encoding="utf-8")
    if source_kind == "saved":
        config_settings.save_config({key: str(source)})
    else:
        monkeypatch.setenv(config_settings.config_env_name(key), str(source))
    if target_kind == "different":
        with pytest.raises(ActionableError, match="移行できない"):
            config_migration.migrate_legacy_settings()
        assert source.read_text(encoding="utf-8") == text
        assert target.read_text(encoding="utf-8") == "ANTHROPIC_API_KEY=other"
    elif target_kind == "source-missing":
        assert _main(tmp_path, "config", "show") == 2
        snapshot = config.settings_snapshot(tmp_path, read_only=True)
        item = snapshot["settings"][key.removesuffix("_file")]
        assert "次の操作" in item["error"] and str(source) in item["error"]
        assert serve_config.resolve_config().host == "127.0.0.1"
    else:
        config_migration.migrate_legacy_settings()
        env_key = key.removesuffix("_file")
        assert env_values.parse(config_settings.load_shared_settings(config_env.path())[env_key]) == env_values.parse(text)
        assert not source.exists() and not target.exists()
        assert target.with_name(filename + ".imported").read_text(encoding="utf-8") == text
        assert key not in config_settings.load_config()
        config_migration.migrate_legacy_settings()


@pytest.mark.windows
def test_fixed_files_are_imported_once_and_deletion_does_not_reimport():
    root = config_settings.config_dir()
    root.mkdir(parents=True, exist_ok=True)
    source = root / "x-api.env"
    source.write_text("X_BEARER_TOKEN=fixture-x", encoding="utf-8")
    assert research_sources.x_token() == "fixture-x"
    config.update_settings({"action": "set", "key": "weekly_research_x_env", "value": ""})
    assert research_sources.x_token() is None
    assert source.with_name("x-api.env.imported").exists()


def test_empty_import_keeps_parent_api_authentication_isolated(monkeypatch):
    root = config_settings.config_dir()
    root.mkdir(parents=True, exist_ok=True)
    (root / "claude-credits.env").write_text("# not configured\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fixture-oauth")
    parent = {"ANTHROPIC_API_KEY": "parent-api", "CLAUDE_CODE_OAUTH_TOKEN": "fixture-oauth"}
    selected = claude_connection.candidates("delegate", env=parent).require_first()
    assert selected.kind == "subscription"
    assert "ANTHROPIC_API_KEY" not in claude_connection.connection_environment(parent, selected)


@pytest.mark.cpu_limit(1.5, reason="2 cloneと実Git同期で接続値の共有・伏せ字・起動時の適用を検証する。")
def test_shared_environment_cli_masking_and_launch_isolation(tmp_path, monkeypatch, capsys):
    hosts = _Hosts(tmp_path, monkeypatch)
    hosts.use("a")
    text = (
        "ANTHROPIC_API_KEY=fixture-api\nANTHROPIC_BASE_URL=https://example.invalid\n"
        "AWS_REGION=us-east-1\nCUSTOM_CONNECTION=payg"
    )
    assert _main(tmp_path, "config", "set", "claude_payg_env", text) == 0
    assert "fixture-api" not in capsys.readouterr().out
    assert "claude_payg_env" not in hosts.local("a")
    config.save_mutable_settings({"claude_worker_connections": "payg", "claude_orchestrator_connections": "payg"})
    hosts.use("b")
    assert _main(tmp_path, "config", "get", "claude_payg_env") == 0
    public = capsys.readouterr().out
    assert "[REDACTED]" in public and "fixture-api" not in public
    assert "https://example.invalid" in public
    snapshot = config.settings_snapshot(tmp_path, read_only=True)
    assert "fixture-api" not in json.dumps(snapshot)
    for role in ("delegate", "orchestrator"):
        selected = claude_connection.candidates(role).require_first()
        assert selected.kind == "payg"
        child = claude_connection.connection_environment(
            {"CUSTOM_CONNECTION": "parent", "CLAUDE_CODE_OAUTH_TOKEN": "oauth"}, selected
        )
        assert child["ANTHROPIC_API_KEY"] == "fixture-api" and child["CUSTOM_CONNECTION"] == "payg"
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in child
    config.update_settings({"action": "set", "key": "claude_payg_env", "value": public.replace("us-east-1", "eu-west-1")})
    hosts.use("a")
    assert env_values.parse(config.resolve_mutable_setting("claude_payg_env"))["AWS_REGION"] == "eu-west-1"
    assert env_values.parse(config.resolve_mutable_setting("claude_payg_env"))["ANTHROPIC_API_KEY"] == "fixture-api"


@pytest.mark.windows
def test_caller_configuration_directory_uses_localappdata_or_xdg(tmp_path):
    home = tmp_path / "home"
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(tmp_path / "local"),
        "APPDATA": str(tmp_path / "roaming"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
    }
    with runtime_environment.bind(runtime_environment.CallerContext(env, tmp_path)):
        assert config_settings.config_dir() == tmp_path / ("local" if os.name == "nt" else "xdg") / "agent-toolkit"
    env = {"HOME": str(home), "USERPROFILE": str(home)}
    with runtime_environment.bind(runtime_environment.CallerContext(env, tmp_path)):
        expected = home / "AppData" / "Local" if os.name == "nt" else home / ".config"
        assert config_settings.config_dir() == expected / "agent-toolkit"


@pytest.mark.windows
@pytest.mark.parametrize("source", ["saved", "environment"])
def test_oldest_claude_path_also_reaches_shared_environment(tmp_path, monkeypatch, source):
    original = tmp_path / "old-api.env"
    original.write_text("ANTHROPIC_API_KEY=fixture", encoding="utf-8")
    if source == "saved":
        config_settings.save_config({"claude_api_env_file": str(original)})
    else:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_API_ENV_FILE", str(original))
    config_migration.check_legacy_environment()
    config_migration.migrate_legacy_settings()
    assert env_values.parse(config.resolve_mutable_setting("claude_payg_env")) == {"ANTHROPIC_API_KEY": "fixture"}
    assert not original.exists()


def test_public_cli_process_saves_and_masks_shared_environment():
    value = "ANTHROPIC_API_KEY=fixture-cli\nANTHROPIC_BASE_URL=https://example.invalid"
    set_result = subprocess.run(
        [sys.executable, "-m", "agent_toolkit.atk", "config", "set", "claude_payg_env", value],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert set_result.returncode == 0, set_result.stderr
    get_result = subprocess.run(
        [sys.executable, "-m", "agent_toolkit.atk", "config", "get", "claude_payg_env"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert get_result.returncode == 0, get_result.stderr
    assert "fixture-cli" not in set_result.stdout + set_result.stderr + get_result.stdout + get_result.stderr
    assert "ANTHROPIC_API_KEY=[REDACTED]" in get_result.stdout
    assert "ANTHROPIC_BASE_URL=https://example.invalid" in get_result.stdout
    assert (
        env_values.parse(config_settings.load_shared_settings(config_env.path())["claude_payg_env"])["ANTHROPIC_API_KEY"]
        == "fixture-cli"
    )


@pytest.mark.parametrize("value", ["ANTHROPIC_API_KEY=fixture-saved", "ANTHROPIC_API_KEY=[REDACTED]"])
def test_masking_does_not_hide_environment_override_on_save(tmp_path, monkeypatch, capsys, value):
    config.save_mutable_settings({"claude_payg_env": "ANTHROPIC_API_KEY=fixture-saved"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV", "ANTHROPIC_API_KEY=fixture-override")
    assert _main(tmp_path, "config", "set", "claude_payg_env", value) == 2
    result = capsys.readouterr()
    assert "AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV" in result.err
    assert "fixture-saved" not in result.out + result.err and "fixture-override" not in result.out + result.err


def _unreachable_notes(tmp_path, monkeypatch, failure: str) -> tuple[_Hosts, pathlib.Path, str]:
    """private-notesの共有先へ届かない端末aを作る。

    資格情報を含むURLが診断へ出ないことも確かめるため埋め込む。  pyfltr: allow-comment
    """
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    hosts = _Hosts(tmp_path, monkeypatch)
    hosts.use("a")
    notes = hosts.notes["a"]
    remote = git.run_git(notes, "remote", "get-url", "origin").stdout.strip()
    unreachable = "https://fixture-user:fixture-secret@127.0.0.1:9/notes.git"
    if failure == "fetch":
        git.run_git(notes, "remote", "set-url", "origin", unreachable)
    else:
        git.run_git(notes, "remote", "set-url", "--push", "origin", unreachable)
    return hosts, notes, remote


def _legacy_env(text: str) -> pathlib.Path:
    root = config_settings.config_dir()
    root.mkdir(parents=True, exist_ok=True)
    source = root / env_values.SETTING_FILES["claude_payg_env"]
    source.write_text(text, encoding="utf-8")
    return source


def _head(notes: pathlib.Path) -> str:
    return git.run_git(notes, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.cpu_limit(2.0, reason="2 cloneと実Git同期で、共有先へ届かない移行と復帰後の送信を検証する。")
@pytest.mark.parametrize("failure", ["fetch", "push"])
def test_env_migration_saves_locally_when_shared_remote_is_unreachable(tmp_path, monkeypatch, capsys, failure):
    """共有先へ届かなくても接続envの移行はローカルのcommitで成功し、復帰後の同期で送られる。

    MCPの起動準備（`claude_connection.isolation_env_files`）から移行するため、通信の失敗で起動を止めない。
    pyfltr: allow-comment
    """
    hosts, notes, remote = _unreachable_notes(tmp_path, monkeypatch, failure)
    (notes / "draft.md").write_text("作業中\n", encoding="utf-8")
    text = "ANTHROPIC_API_KEY=fixture-api-secret\nANTHROPIC_BASE_URL=https://example.invalid\n"
    source = _legacy_env(text)

    assert claude_connection.isolation_env_files() == (config_env.reference("claude_payg_env"),)

    shared = config_settings.load_shared_settings(config_env.path())
    assert env_values.parse(shared["claude_payg_env"]) == env_values.parse(text)
    assert not source.exists() and source.with_name(source.name + ".imported").read_text(encoding="utf-8") == text
    assert git.run_git(notes, "rev-list", "--count", "@{u}..HEAD").stdout.strip() == "1"
    assert not git.run_git(notes, "status", "--porcelain", "--", config_settings.SHARED_SETTINGS_FILENAME).stdout
    assert (notes / "draft.md").read_text(encoding="utf-8") == "作業中\n"
    output = capsys.readouterr()
    assert "fixture-secret" not in output.out + output.err and "fixture-api-secret" not in output.out + output.err
    assert "送信を保留した" in output.err

    git.run_git(notes, "remote", "set-url", *(() if failure == "fetch" else ("--push",)), "origin", remote)
    with sync.repo_lock(notes):
        sync.push_pending_commits(notes)
    assert git.run_git(notes, "rev-list", "--count", "@{u}..HEAD").stdout.strip() == "0"
    hosts.use("b")
    assert env_values.parse(config.resolve_mutable_setting("claude_payg_env")) == env_values.parse(text)


def test_env_migration_offline_keeps_mismatch_as_failure(tmp_path, monkeypatch, capsys):
    """共有先へ届かない時も、共有設定の別の値は上書きせずに失敗し、値を出力しない。  pyfltr: allow-comment"""
    hosts = _Hosts(tmp_path, monkeypatch)
    hosts.use("a")
    config.save_mutable_settings({"claude_payg_env": "ANTHROPIC_API_KEY=fixture-shared-secret"})
    capsys.readouterr()
    notes = hosts.notes["a"]
    git.run_git(notes, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    source = _legacy_env("ANTHROPIC_API_KEY=fixture-local-secret\n")
    before = _head(notes)

    with pytest.raises(ActionableError) as raised:
        config_migration.migrate_legacy_settings()

    assert source.exists() and not source.with_name(source.name + ".imported").exists()
    assert _head(notes) == before
    output = capsys.readouterr()
    shown = str(raised.value) + output.out + output.err
    assert "fixture-shared-secret" not in shown and "fixture-local-secret" not in shown


@pytest.mark.parametrize("failure", ["commit", "dirty"])
def test_env_migration_offline_keeps_save_failure_as_failure(tmp_path, monkeypatch, failure):
    """共有先へ届かない時も、commitの失敗と共有設定の未保存の変更は従来どおり失敗とし、元のenvを残す。  pyfltr: allow-comment"""
    _hosts, notes, _remote = _unreachable_notes(tmp_path, monkeypatch, "fetch")
    shared_path = config_env.path()
    if failure == "commit":

        def fail_commit(*_args, **_kwargs):
            raise subprocess.CalledProcessError(1, ["git", "commit"])

        monkeypatch.setattr(sync, "commit_and_push", fail_commit)
    else:
        shared_path.write_text("{}\n", encoding="utf-8")
    source = _legacy_env("ANTHROPIC_API_KEY=fixture-api-secret\n")
    before = _head(notes)

    with pytest.raises(ActionableError):
        config_migration.migrate_legacy_settings()

    assert source.exists() and not source.with_name(source.name + ".imported").exists()
    assert _head(notes) == before
    if failure == "commit":
        assert not shared_path.exists()


def test_env_migration_offline_completes_after_old_version_left_unpushed_commit(tmp_path, monkeypatch, capsys):
    """旧版がpushの失敗で残した未送信のcommitと元のenvから、更新後の版が手作業なしに移行を終える。

    2.323.1はローカルへcommitした後のpush失敗で移行を中断し、envファイルを退避せずに残していた。
    pyfltr: allow-comment
    """
    hosts, notes, remote = _unreachable_notes(tmp_path, monkeypatch, "fetch")
    text = "ANTHROPIC_API_KEY=fixture-api-secret\n"
    source = _legacy_env(text)
    shared_path = config_env.path()
    shared_path.write_text(
        json.dumps({"claude_payg_env": env_values.encode(env_values.read(str(source)))}, indent=2) + "\n", encoding="utf-8"
    )
    git.run_git(notes, "add", shared_path.name)
    git.run_git(notes, "commit", "-m", "chore: update shared agent settings")
    before = _head(notes)

    config_migration.migrate_legacy_settings()

    assert _head(notes) == before
    assert not source.exists() and source.with_name(source.name + ".imported").is_file()
    assert "fixture-api-secret" not in "".join(capsys.readouterr())
    git.run_git(notes, "remote", "set-url", "origin", remote)
    with sync.repo_lock(notes):
        sync.push_pending_commits(notes)
    hosts.use("b")
    assert env_values.parse(config.resolve_mutable_setting("claude_payg_env")) == env_values.parse(text)
