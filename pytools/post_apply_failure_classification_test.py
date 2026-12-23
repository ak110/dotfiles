"""post-applyの工程の失敗を、失敗した操作の種類で分類することを`post_apply.main`の終了コードで確かめる。

分類の基準は`pytools._internal.post_apply_outcome.PostApplyOutcome`が定める。
取得・導入の失敗は警告とスキップで終了コード0、設定の書き換え・撤去の失敗は失敗で終了コード1になる。
`DEFAULT_STEPS`の全工程について、各工程の失敗経路を模す手段を`_SIMULATIONS`に持ち、
工程を加えたときに表への追加漏れを`test_simulations_cover_all_default_steps`が検出する。
"""

import datetime
import json
import os
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest
from agent_toolkit._common import windows_security
from agent_toolkit._testing.git_repository import init_repository

from pytools import post_apply
from pytools._internal import (
    antigravity_plugin,
    apply_dotfiles_plugins,
    claude_common,
    claude_plugin_references,
    cleanup_paths,
    cleanup_user_path,
    common,
    external_web_guidance,
    host_roles,
    install_claude_plugins,
    install_codex_plugins,
    install_libarchive,
    install_opencode_toolkit,
    obfuscate_config_secrets,
    post_apply_outcome,
    prune_agents_generations,
    prune_claude_plugin_cache,
    prune_codex_sessions,
    prune_foreign_tools,
    remove_codex_claude_mcp,
    remove_legacy_codex_mcp_from_claude,
    removed_paths,
    restore_agent_toolkit_acl,
    restore_codex_logs,
    setup_agy_cli,
    setup_cli_common,
    setup_codex_cli,
    setup_codex_links,
    setup_commit_hook,
    setup_desktop_commander_mcp,
    setup_git_linux,
    setup_git_windows,
    setup_herdr_cli,
    setup_media_remote,
    setup_mise,
    setup_opencode_cli,
    setup_registry,
    setup_sendto_shortcuts,
    setup_statusline_binary,
    setup_tmpfiles_clean,
    setup_tmux_plugins,
    update_claude_settings,
    update_npmrc,
    update_vscode_settings,
    warmup_agents_server,
    winutils,
)

_Simulation = Callable[[pytest.MonkeyPatch, Path], None]
_PROGRAMMING_ERRORS = ("AttributeError", "TypeError", "KeyError", "NameError", "AssertionError", "StopIteration")


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _raise(error: Exception) -> Callable[..., object]:
    def fail(*_args: object, **_kwargs: object) -> object:
        raise error

    return fail


# --- 取得・導入の失敗（スキップ、終了コード0） ---


def _mise_install_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(setup_mise, "find_mise_binary", lambda: None)
    monkeypatch.setattr(setup_mise.setup_mise_binary, "ensure_mise_installed", lambda: False)


def _mise_update_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_mise, "find_mise_binary", lambda: tmp_path / "mise")
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: _completed(1, stderr="network"))


def _git_listing_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_git_windows.shutil, "which", lambda *_args, **_kwargs: str(tmp_path / "winget"))
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: _completed(1, stderr="network"))


def _git_version_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(setup_git_linux.common, "run_subprocess", lambda *_args, **_kwargs: None)


def _codex_cli_installer_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(setup_cli_common, "find_windows_cli_processes", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(setup_codex_cli, "_run_installer", lambda _client: _completed(1, stderr="network"))


def _claude_cli_installer_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup_cli_common, "find_windows_cli_processes", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(setup_cli_common, "run_official_installer", lambda *_args, **_kwargs: (None, "取得に失敗"))


def _agy_cli_installer_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_agy_cli, "_launcher_path", lambda: tmp_path / "agy")
    monkeypatch.setattr(setup_cli_common, "run_official_installer", lambda *_args, **_kwargs: (None, "取得に失敗"))


def _agy_cli_update_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    launcher = tmp_path / "agy"
    launcher.touch()
    monkeypatch.setattr(setup_agy_cli, "_launcher_path", lambda: launcher)
    monkeypatch.setattr(setup_agy_cli, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: _completed(1, stderr="network"))


def _agy_web_guidance_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(external_web_guidance.shutil, "which", lambda *_args, **_kwargs: str(tmp_path / "npx"))
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: _completed(1, stderr="network unavailable"))


def _opencode_cli_installer_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_opencode_cli, "find_launcher", lambda: None)
    monkeypatch.setattr(setup_opencode_cli.shutil, "which", lambda name: str(tmp_path / name))
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: _completed(1, stderr="registry unreachable"))


def _herdr_cli_installer_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_herdr_cli, "_launcher_path", lambda: tmp_path / "herdr")
    monkeypatch.setattr(setup_cli_common, "run_official_installer", lambda *_args, **_kwargs: (None, "取得に失敗"))


def _opencode_toolkit_cli_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(setup_opencode_cli, "find_launcher", lambda: None)


def _tmux_clone_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_tmux_plugins, "_TMUX_PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(
        setup_tmux_plugins,
        "_PLUGINS",
        (
            setup_tmux_plugins._Plugin(
                dest=tmp_path / "plugins" / "p", origin="https://example.invalid/p.git", pin="v1", pin_is_tag=True
            ),
        ),
    )
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: _completed(128, stderr="unreachable"))


def _commit_hook_install_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = init_repository(tmp_path / "dotfiles", files={".pre-commit-config.yaml": "repos: []\n"}, commit_message="基点")
    monkeypatch.setattr(setup_commit_hook.common, "find_dotfiles_root", lambda: repo)
    monkeypatch.setattr(setup_commit_hook, "_prek", lambda _root: sys.executable)


def _claude_plugins_install_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(install_claude_plugins, "_install_plugins", _raise(RuntimeError("agent-toolkit (install)")))


def _codex_plugins_add_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(common, "resolve_executable", lambda _name, **_kwargs: tmp_path / "codex")
    monkeypatch.setattr(install_codex_plugins, "_remove_unused_plugins", _raise(RuntimeError("Codex plugin addに失敗")))


def _prepare_warmup_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "agent-toolkit"
    script = root / "agent_toolkit" / "agents_server_mcp.py"
    script.parent.mkdir(parents=True)
    script.touch()
    lock = root / "scripts" / "launch.py.lock"
    lock.parent.mkdir()
    lock.write_text("version = 1\n", encoding="utf-8")
    config = warmup_agents_server.config_settings.config_file_path()
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps({"repositories": json.dumps({"github.com/ak110/dotfiles": {"edit": "allow", "path": str(tmp_path)}})}),
        encoding="utf-8",
    )
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(common, "resolve_executable", lambda name, **_kwargs: tmp_path / name)
    monkeypatch.setattr(warmup_agents_server, "_targets", lambda: [script])
    python = tmp_path / "python"
    python.touch()
    return script, python


def _uv_environment_build_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _prepare_warmup_failure(monkeypatch, tmp_path)
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: _completed(1, stderr="resolution failed"))


def _warmup_summary_after_later_step(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    monkeypatch.setattr(post_apply, "_UPDATE_LOG_PATH", tmp_path / "update-dotfiles.log")
    monkeypatch.setattr(post_apply.sync_report, "REPORT_PATH", tmp_path / "state" / "sync-report.json")
    marker = tmp_path / "later-step"

    def later():
        marker.touch()
        return post_apply_outcome.PostApplyOutcome()

    steps: list[post_apply._StepSpec | tuple[str, Callable[[], post_apply_outcome.PostApplyOutcome]]] = [
        ("warmup", warmup_agents_server.run),
        post_apply._StepSpec("後続", later, after_all_preceding=True),  # noqa: SLF001
    ]
    with pytest.raises(SystemExit) as ended:
        post_apply.main(runner=lambda: post_apply.run(steps))

    assert ended.value.code == 1 and marker.is_file()
    data = json.loads((tmp_path / "state" / "sync-report.json").read_text(encoding="utf-8"))
    (failed,) = data["post_apply"]["failed_steps"]
    assert failed["name"] == "warmup"
    return str(failed["reason"])


@pytest.mark.parametrize(
    ("failed_stage", "diagnostic"),
    [("--prepare", "prepare denied"), ("--check-dependencies", "dependency bad")],
)
def test_warmup_failure_reaches_summary_after_later_step(monkeypatch, tmp_path, capsys, failed_stage, diagnostic):
    script, python = _prepare_warmup_failure(monkeypatch, tmp_path)

    def run(command, **_kwargs):
        if command[1:3] == ["python", "find"]:
            return _completed(0, stdout=str(python))
        return _completed(1, stderr=diagnostic) if failed_stage in command else _completed(0)

    async def check(command):
        return warmup_agents_server.plugin_warmup.CommandOutcome(command, run(command), 0)

    monkeypatch.setattr(common, "run_subprocess", run)
    monkeypatch.setattr(warmup_agents_server.plugin_warmup, "check_command", check)
    reason = _warmup_summary_after_later_step(monkeypatch, tmp_path)

    assert failed_stage in reason and diagnostic in reason and str(script) in reason
    assert diagnostic in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["checkout", "cache"])
@pytest.mark.parametrize("other_target", [False, True])
def test_missing_current_dependency_lock_fails_after_later_step(monkeypatch, tmp_path, capsys, missing, other_target):
    checkout_script, python = _prepare_warmup_failure(monkeypatch, tmp_path)
    claude_home = tmp_path / "claude"
    cache = claude_home / "plugins" / "cache" / claude_common.MARKETPLACE_NAME / "agent-toolkit" / "current"
    cache_script = cache / "agent_toolkit" / "agents_server_mcp.py"
    cache_script.parent.mkdir(parents=True)
    cache_script.touch()
    cache_lock = cache / "scripts" / "launch.py.lock"
    cache_lock.parent.mkdir(parents=True)
    cache_lock.write_text("version = 1\n", encoding="utf-8")
    monkeypatch.setattr(claude_common, "CLAUDE_HOME", claude_home)
    failed, other = (checkout_script, cache_script) if missing == "checkout" else (cache_script, checkout_script)
    lock = failed.parents[1] / "scripts" / "launch.py.lock"
    lock.unlink()
    monkeypatch.setattr(warmup_agents_server, "_targets", lambda: [failed, other] if other_target else [failed])
    monkeypatch.setattr(warmup_agents_server.post_apply_cache, "matches", lambda *_args: False)
    monkeypatch.setattr(warmup_agents_server.windows_security, "is_elevated_above_user_processes", lambda: False)
    monkeypatch.setattr(
        common, "run_subprocess", lambda command, **_kwargs: _completed(0, stdout=str(python) if "find" in command else "")
    )
    started = []

    async def check(command):
        return warmup_agents_server.plugin_warmup.CommandOutcome(command, _completed(0), 0)

    async def startup(command):
        started.append(Path(command[-1]))
        return warmup_agents_server._StartupOutcome(True, "起動確認済み")

    monkeypatch.setattr(warmup_agents_server.plugin_warmup, "check_command", check)
    monkeypatch.setattr(warmup_agents_server, "_check_startup", startup)

    reason = _warmup_summary_after_later_step(monkeypatch, tmp_path)

    assert str(failed) in reason and "共有依存環境の準備に失敗" in reason and "launch.py.lock" in reason
    assert "launch.py.lock" in capsys.readouterr().err
    assert started == ([other] if other_target else [])


def _libarchive_download_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(install_libarchive, "_is_loadable", lambda: False)
    monkeypatch.setattr(install_libarchive, "_download_dlls", _raise(OSError("network unreachable")))


def _statusline_build_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(setup_statusline_binary, "_find_development_tree", _raise(RuntimeError("ビルドに失敗")))


# --- 設定の書き換え・撤去の失敗（失敗、終了コード1） ---


def _bin_path_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(winutils, "append_user_path", _raise(PermissionError("denied")))


def _msys_env_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(winutils, "read_user_env_var", lambda _name: (None, 1))
    monkeypatch.setattr(winutils, "import_winreg", lambda: type("_Winreg", (), {"REG_SZ": 1}))
    monkeypatch.setattr(winutils, "write_user_env_var", _raise(PermissionError("denied")))


def _user_env_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "share").mkdir()
    (tmp_path / "share" / "user.env").write_text("KEY=1\n", encoding="utf-8")
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(winutils, "read_user_env_var", lambda _name: (None, 1))
    monkeypatch.setattr(winutils, "import_winreg", lambda: type("_Winreg", (), {"REG_SZ": 1}))
    monkeypatch.setattr(winutils, "write_user_env_var", _raise(PermissionError("denied")))


def _vscode_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    monkeypatch.setattr(update_vscode_settings, "_settings_path", lambda **_kwargs: settings)
    monkeypatch.setattr(common, "write_settings_hybrid", lambda *_args, **_kwargs: False)


def _ssh_config_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    conf_d = tmp_path / ".ssh" / "conf.d"
    conf_d.mkdir(parents=True)
    (conf_d / "a.conf").write_text("Host a\n", encoding="utf-8")
    monkeypatch.setattr(common, "atomic_write_text", lambda *_args, **_kwargs: False)


def _cleanup_removal_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base = tmp_path / "home" / ".claude"
    (base / "old").mkdir(parents=True)
    entry = cleanup_paths.RemovedPath(Path("old"), datetime.date.today())
    monkeypatch.setattr(removed_paths, "_REMOVED_PATHS", {base: [entry]})
    monkeypatch.setattr(removed_paths, "_REMOVED_PATHS_IF_CONTENT", {})
    monkeypatch.setattr(cleanup_paths.shutil, "rmtree", _raise(PermissionError("denied")))


def _npm_config_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    npmrc = tmp_path / ".npmrc"
    original_write_text = Path.write_text

    def fail_npmrc_write(
        self: Path, data: str, encoding: str | None = None, errors: str | None = None, newline: str | None = None
    ) -> int:
        if self == npmrc:
            raise PermissionError("EACCES")
        return original_write_text(self, data, encoding=encoding, errors=errors, newline=newline)

    monkeypatch.setattr(Path, "write_text", fail_npmrc_write)


def _pnpm_config_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(update_npmrc.shutil, "which", lambda _name: str(tmp_path / "pnpm"))
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: _completed(1, stderr="EACCES"))


def _codex_claude_mcp_removal_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(remove_codex_claude_mcp.codex_runtime, "find_runtime_launcher", lambda **_kwargs: tmp_path / "codex")
    results = iter([_completed(0, stdout="{}"), _completed(1, stderr="permission denied")])
    monkeypatch.setattr(remove_codex_claude_mcp.common, "run_subprocess", lambda *_args, **_kwargs: next(results))


def _opencode_toolkit_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(setup_opencode_cli, "find_launcher", lambda: tmp_path / "opencode")
    monkeypatch.setattr(install_opencode_toolkit, "sync", _raise(OSError("配布ファイルの書き込みに失敗")))


def _codex_link_blocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "dotfiles" / "src").mkdir(parents=True)
    (tmp_path / ".codex" / "skills" / "x").mkdir(parents=True)
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path / "dotfiles")
    monkeypatch.setattr(setup_codex_links, "CODEX_HOME", tmp_path / ".codex")
    monkeypatch.setattr(setup_codex_links, "_LINKS", {Path("skills/x"): Path("src")})


def _codex_logs_copy_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(restore_codex_logs, "_restore", _raise(OSError("No space left on device")))


def _plugin_cache_removal_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "plugins" / "cache" / "market" / "plugin"
    for index in range(4):
        version = cache / f"1.0.{index}"
        version.mkdir(parents=True)
        os.utime(version, (index + 1, index + 1))
    monkeypatch.setattr(prune_claude_plugin_cache, "_INSTALLED_PLUGINS_PATH", tmp_path / "plugins" / "installed_plugins.json")
    monkeypatch.setattr(prune_claude_plugin_cache, "_current_install_paths", lambda: {("market", "plugin"): {cache / "1.0.3"}})
    # 開発機で稼働中のClaude Codeを参照判定へ混ぜず、削除の失敗の分類だけを確かめる。
    monkeypatch.setattr(claude_plugin_references, "scan", lambda: ())
    monkeypatch.setattr(prune_claude_plugin_cache.shutil, "rmtree", _raise(PermissionError("denied")))


def _codex_session_prune_start_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(prune_codex_sessions, "_state_directory", lambda: tmp_path / "state")
    monkeypatch.setattr(prune_codex_sessions.common, "resolve_executable", lambda _name: tmp_path / "codex")
    monkeypatch.setattr(prune_codex_sessions.prune_installation, "start_detached_post_apply", _raise(OSError("spawn failed")))


def _codex_snapshot_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(post_apply.codex_plugin_manifests, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(post_apply.codex_plugin_manifests, "sync", _raise(OSError("派生JSONの書き込みに失敗")))


def _legacy_codex_mcp_removal_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(common, "resolve_executable", lambda _name, **_kwargs: tmp_path / "claude")
    monkeypatch.setattr(
        remove_legacy_codex_mcp_from_claude, "_load_user_codex", lambda: {"command": "codex", "args": ["mcp-server"]}
    )
    monkeypatch.setattr(claude_common, "run_claude", lambda *_args, **_kwargs: _completed(1, stderr="locked"))


def _claude_settings_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(update_claude_settings, "_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(update_claude_settings, "_CONFIG_PATH", tmp_path / ".claude.json")
    monkeypatch.setattr(common, "write_settings_hybrid", lambda *_args, **_kwargs: False)


def _agy_plugin_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(common, "resolve_executable", lambda _name, **_kwargs: tmp_path / "agy")
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(antigravity_plugin, "sync", _raise(OSError("配布ファイルの書き込みに失敗")))


def _gemini_settings_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(common, "write_settings_hybrid", lambda *_args, **_kwargs: False)


def _euryale_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "dotfiles"
    manifest = root / "agent-toolkit" / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"version": "1.0.0"}), encoding="utf-8")
    uv = tmp_path / "uv"
    uv.write_text("", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(host_roles, "is_linux_server", lambda: True)
    monkeypatch.setattr(common, "resolve_uv_path", lambda: uv)
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: root)
    monkeypatch.setattr(common, "atomic_write_text", lambda *_args, **_kwargs: False)
    return root


def _atk_serve_launcher_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _euryale_root(monkeypatch, tmp_path)


def _autoupdate_removal_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    unit = tmp_path / ".config/systemd/user/dotfiles-autoupdate.timer"
    unit.parent.mkdir(parents=True)
    unit.touch()
    monkeypatch.setattr(setup_tmpfiles_clean.shutil, "which", lambda _name: None)


def _registry_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    del tmp_path
    monkeypatch.setattr(setup_registry, "_apply_all", _raise(PermissionError("access denied")))


def _sendto_shortcut_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    setup_sendto_shortcuts._sendto_dir().mkdir(parents=True)
    for shortcut in setup_sendto_shortcuts._SHORTCUTS:
        target = tmp_path / shortcut.target_relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: None)


def _media_remote_removal_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    startup = setup_media_remote._startup_dir()
    startup.mkdir(parents=True)
    lnk = startup / setup_media_remote.LNK_NAME
    lnk.write_text("", encoding="utf-8")
    monkeypatch.setattr(setup_media_remote.host_roles.socket, "gethostname", lambda: "other")
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == lnk:
            raise PermissionError("in use")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)


def _desktop_commander_mcp_settings_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_desktop_commander_mcp.host_roles.socket, "gethostname", lambda: "stheno")
    monkeypatch.setenv("MCP_PROXY_CONF", str(tmp_path / "conf"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))


def _desktop_commander_mcp_register_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_desktop_commander_mcp.host_roles.socket, "gethostname", lambda: "stheno")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    launch = (tmp_path / "node.exe", tmp_path / "supergateway.js", tmp_path / "desktop-commander.js")
    monkeypatch.setattr(setup_desktop_commander_mcp, "_prerequisites", lambda: launch)
    monkeypatch.setattr(
        setup_desktop_commander_mcp.desktop_commander_runtime, "prepare", lambda *_args: (tmp_path / "pythonw.exe", *launch)
    )
    monkeypatch.setattr(setup_desktop_commander_mcp, "_read_tasks", dict)
    monkeypatch.setattr(setup_desktop_commander_mcp, "_run_powershell", _raise(OSError("Access is denied")))


def _user_path_write_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(winutils, "read_user_env_var", lambda _name: (f"{tmp_path};{tmp_path}", 2))
    monkeypatch.setattr(winutils, "read_system_env_var", lambda _name: ("", 2))
    monkeypatch.setattr(winutils, "write_user_env_var", _raise(PermissionError("denied")))
    monkeypatch.setattr(cleanup_user_path.os, "environ", {"USERPROFILE": str(tmp_path)})


def _dotfiles_plugin_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, operation: str) -> None:
    root = tmp_path / "dotfiles"
    plugin = root / "plugins" / "custom"
    (plugin / ".chezmoi-source").mkdir(parents=True)
    (plugin / "post_apply.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: root)
    monkeypatch.setattr(common, "resolve_uv_path", lambda: tmp_path / "uv")
    monkeypatch.setattr(apply_dotfiles_plugins.shutil, "which", lambda _name: str(tmp_path / "chezmoi"))

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        failed = (operation == "apply" and "apply" in argv) or (operation == "post_apply.py" and "--script" in argv)
        return _completed(7, stderr="permission denied") if failed else _completed(0)

    monkeypatch.setattr(common, "run_subprocess", run)


def _dotfiles_plugin_apply_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _dotfiles_plugin_fails(monkeypatch, tmp_path, operation="apply")


def _dotfiles_plugin_post_apply_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _dotfiles_plugin_fails(monkeypatch, tmp_path, operation="post_apply.py")


def _foreign_tools_mise_listing_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(prune_foreign_tools.setup_mise_binary, "find_mise_binary", lambda: tmp_path / "mise")
    monkeypatch.setattr(prune_foreign_tools.common, "run_subprocess", lambda *_args, **_kwargs: None)


def _atk_acl_restore_blocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    blocked = windows_security.InheritanceRepair(blocked=((tmp_path / "services", "アクセスが拒否されました。"),))
    monkeypatch.setattr(restore_agent_toolkit_acl.windows_security, "restore_inheritance", lambda _root: blocked)


def _agents_generations_registry_unreadable(monkeypatch: pytest.MonkeyPatch, _tmp_path: Path) -> None:
    monkeypatch.setattr(prune_agents_generations.service_prune, "_service_processes", list)
    monkeypatch.setattr(prune_agents_generations.service_prune, "prune", _raise(OSError("generations.lock")))


def _config_secrets_write_fails(monkeypatch: pytest.MonkeyPatch, _tmp_path: Path) -> None:
    monkeypatch.setattr(obfuscate_config_secrets.dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(obfuscate_config_secrets.windows_security, "is_elevated_above_user_processes", lambda: False)
    monkeypatch.setattr(
        obfuscate_config_secrets.config_settings, "obfuscate_stored_secrets", _raise(PermissionError("config.json"))
    )


# 工程名ごとに、失敗を模す手段と期待する終了コードの組を並べる。
# 1つの工程が取得と書き換えの両方を行う場合は、両方の組を並べる。
_SIMULATIONS: dict[str, list[tuple[_Simulation, int]]] = {
    "bin PATH 登録 (Windows)": [(_bin_path_write_fails, 1)],
    "MSYS 環境変数 (Windows)": [(_msys_env_write_fails, 1)],
    "user.env 環境変数 (Windows)": [(_user_env_write_fails, 1)],
    "agent-toolkit 状態ディレクトリのACL修復 (Windows)": [(_atk_acl_restore_blocked, 1)],
    "VSCode 設定": [(_vscode_write_fails, 1)],
    "SSH config": [(_ssh_config_write_fails, 1)],
    "旧配布物の削除": [(_cleanup_removal_fails, 1)],
    "npm/pnpm サプライチェーン対策": [(_npm_config_write_fails, 1)],
    "mise セットアップ": [(_mise_install_fails, 0)],
    "mise 管理ツールの更新": [(_mise_update_fails, 0)],
    "mise 管理ツールと重複する導入物の削除": [(_foreign_tools_mise_listing_fails, 0)],
    "pnpm サプライチェーン対策": [(_pnpm_config_write_fails, 1)],
    "Codex CLI の導入": [(_codex_cli_installer_fails, 0)],
    "Codex CLI の更新": [(_codex_cli_installer_fails, 0)],
    "Codex の Claude MCP 登録削除": [(_codex_claude_mcp_removal_fails, 1)],
    "Claude Code CLI の導入": [(_claude_cli_installer_fails, 0)],
    "Claude Code CLI の更新": [(_claude_cli_installer_fails, 0)],
    "Antigravity CLI の導入": [(_agy_cli_installer_fails, 0)],
    "Antigravity CLI の更新": [(_agy_cli_update_fails, 0)],
    "Antigravity Web品質ガイド": [(_agy_web_guidance_fails, 0)],
    "OpenCode CLI の導入": [(_opencode_cli_installer_fails, 0)],
    "OpenCode toolkit の同期": [(_opencode_toolkit_cli_missing, 0), (_opencode_toolkit_write_fails, 1)],
    "Herdr CLI の導入": [(_herdr_cli_installer_fails, 0)],
    "Herdr CLI の更新": [(_herdr_cli_installer_fails, 0)],
    "Codex リンクの同期": [(_codex_link_blocked, 1)],
    "Codex 診断ログの通常ストレージ復元 (Linux)": [(_codex_logs_copy_fails, 1)],
    "tmux プラグインの導入 (Linux)": [(_tmux_clone_fails, 0)],
    "dotfiles の commit・push 検査 hook": [(_commit_hook_install_fails, 0)],
    "Claude Code plugin のインストール": [(_claude_plugins_install_fails, 0)],
    "Claude Code plugin cache の旧版削除": [(_plugin_cache_removal_fails, 1)],
    "Codex 古いセッションの削除": [(_codex_session_prune_start_fails, 1)],
    "Codex plugin snapshot の生成": [(_codex_snapshot_write_fails, 1)],
    "Codex plugin のインストール": [(_codex_plugins_add_fails, 0)],
    "agents_serverのuv環境ウォームアップ": [(_uv_environment_build_fails, 1)],
    "agents_server 旧世代の片付け": [(_agents_generations_registry_unreadable, 1)],
    "atk config の資格情報の難読化": [(_config_secrets_write_fails, 1)],
    "旧Codex User scope MCP登録の移行": [(_legacy_codex_mcp_removal_fails, 1)],
    "Claude 設定": [(_claude_settings_write_fails, 1)],
    "Gemini 設定": [(_gemini_settings_write_fails, 1)],
    "Antigravity plugin の生成と登録": [(_agy_plugin_write_fails, 1)],
    "libarchive (Windows)": [(_libarchive_download_fails, 0)],
    "claude-statusline バイナリの取得": [(_statusline_build_fails, 0)],
    "atk serve の導入設定": [(_atk_serve_launcher_write_fails, 1)],
    "一時ファイルの経過削除タイマー セットアップ (Linux)": [(_autoupdate_removal_fails, 1)],
    "Windowsレジストリ設定": [(_registry_write_fails, 1)],
    "SendTo ショートカット (Windows)": [(_sendto_shortcut_fails, 1)],
    "メディアリモコン自動起動 (Windows/media_remote)": [(_media_remote_removal_fails, 1)],
    "dotfilesプラグインの反映": [(_dotfiles_plugin_apply_fails, 1), (_dotfiles_plugin_post_apply_fails, 1)],
    "Git の版の確認 (Linux)": [(_git_version_fails, 0)],
    "Git の更新 (Windows)": [(_git_listing_fails, 0)],
    "DesktopCommanderBridge・McpAuthProxy (Windows/desktop_commander_mcp)": [
        (_desktop_commander_mcp_settings_missing, 0),
        (_desktop_commander_mcp_register_fails, 1),
    ],
    "ユーザー PATH 整理 (Windows)": [(_user_path_write_fails, 1)],
}

_CASES = [
    pytest.param(name, simulation, exit_code, id=f"{name}-{getattr(simulation, '__name__', '')}")
    for name, simulations in _SIMULATIONS.items()
    for simulation, exit_code in simulations
]


def test_simulations_cover_all_default_steps() -> None:
    """分類の表が`DEFAULT_STEPS`の全工程を持つ。"""
    assert set(_SIMULATIONS) == {step.name for step in post_apply.DEFAULT_STEPS}


@pytest.mark.parametrize(("name", "simulation", "exit_code"), _CASES)
def test_failure_classification_per_step(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    name: str,
    simulation: _Simulation,
    exit_code: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """取得・導入の失敗はスキップで終了コード0、設定の書き換え・撤去の失敗は失敗で終了コード1になる。"""
    monkeypatch.setattr(post_apply, "_UPDATE_LOG_PATH", tmp_path / "update-dotfiles.log")
    monkeypatch.setattr(post_apply.sync_report, "REPORT_PATH", tmp_path / "state" / "sync-report.json")
    step = next(step for step in post_apply.DEFAULT_STEPS if step.name == name)
    simulation(monkeypatch, tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        post_apply.main(runner=lambda: post_apply.run([(step.name, step.run)]))

    assert exc_info.value.code == exit_code
    report = json.loads((tmp_path / "state" / "sync-report.json").read_text(encoding="utf-8"))
    failed_steps = report["post_apply"]["failed_steps"]
    if simulation is _desktop_commander_mcp_register_fails:
        assert "Access is denied" in failed_steps[0]["reason"]
    assert [failed["name"] for failed in failed_steps] == ([name] if exit_code else [])
    # 模した失敗とは別の不具合（属性の誤りなど）で失敗していないことを確かめる。
    assert not [failed for failed in failed_steps if (failed["reason"] or "").startswith(_PROGRAMMING_ERRORS)]
    if failed_steps:
        captured = capsys.readouterr()
        assert "次の操作:" in captured.err
        assert all(failed["reason"] and "失敗時の次の操作" not in failed["reason"] for failed in failed_steps)
        assert "次の操作:" in (tmp_path / "update-dotfiles.log").read_text(encoding="utf-8")


def test_install_and_write_failures_in_one_step_are_classified_separately(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """取得と書き換えの両方を行う工程は、書き換えの失敗だけを失敗と数える。"""
    del tmp_path
    monkeypatch.setattr(install_libarchive, "_is_loadable", lambda: True)
    monkeypatch.setattr(install_libarchive, "_persist_libarchive_env_var", _raise(PermissionError("denied")))
    outcome = install_libarchive.run()
    assert outcome.failure is not None
    assert "LIBARCHIVE" in outcome.failure
