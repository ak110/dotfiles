"""更新工程の内容一致による省略と、Windowsの報告出力に対する診断を検証する。"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pytools._internal import (
    claude_common,
    claude_marketplace,
    claude_plugin_references,
    common,
    external_pstack,
    install_claude_plugins,
    install_codex_plugins,
    plugin_warmup,
    post_apply_cache,
    setup_mise,
    setup_mise_common,
    setup_mise_gcloud,
    warmup_agents_server,
)


@pytest.fixture(name="mise")
def _mise(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[list[list[str]], dict[str, Any], Path]:
    binary = tmp_path / "mise"
    binary.write_bytes(b"mise")
    config = tmp_path / "mise.toml"
    config.write_text('[tools]\nnode = "24"\n', encoding="utf-8")
    data = tmp_path / "data"
    (data / "shims").mkdir(parents=True)
    monkeypatch.setenv("MISE_DATA_DIR", str(data))
    monkeypatch.setenv("CHEZMOI_WORKING_TREE", str(tmp_path))
    monkeypatch.setattr(setup_mise, "find_mise_binary", lambda: binary)
    monkeypatch.setattr(setup_mise_common, "is_windows", lambda: False)
    monkeypatch.setattr(setup_mise.setup_desktop_commander_mcp, "needs_shared_tools", lambda: False)
    calls: list[list[str]] = []
    responses: dict[str, Any] = {}
    responses["environment"] = []

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        responses["environment"].append(dict(_kwargs.get("env_overrides", {})))
        args = command[1:]
        output = ""
        if "--tracked-configs" in args:
            # mise 2026.12.15は、この指定では`--json`を付けてもパスだけを1行ずつ返す。  pyfltr: allow-comment
            output = f"{config}\n"
        elif args[:2] == ["config", "ls"]:
            output = json.dumps([{"path": str(config), "tools": ["node"], "override": False}])
        elif args[:1] == ["ls"]:
            output = json.dumps({"node": [{"version": responses.get("installed", "24"), "installed": True}]})
        elif args == ["--version"]:
            output = "2026.10.19 windows-x64 (2026-10-24)"
        elif command[:2] == ["winget", "show"]:
            output = "見つかりました mise-en-place [jdx.mise]\nバージョン\n----------\n" + responses.get(
                "candidate", "2026.10.12"
            )
        result = responses.get(" ".join(args))
        return (
            result if isinstance(result, subprocess.CompletedProcess) else subprocess.CompletedProcess(command, 0, output, "")
        )

    monkeypatch.setattr(common, "run_subprocess", run)
    return calls, responses, config


@pytest.mark.parametrize("candidate", ["2026.10.12", "2026.10.19"])
def test_winget_skips_equal_or_older_candidate(mise, monkeypatch: pytest.MonkeyPatch, candidate: str) -> None:
    calls, responses, _config = mise
    responses["candidate"] = candidate
    monkeypatch.setattr(setup_mise_common, "is_windows", lambda: True)
    monkeypatch.setattr(setup_mise, "find_mise_binary", lambda: Path(r"C:\Microsoft\WinGet\Links\mise.exe"))
    setup_mise.update()
    setup_mise.update()
    assert not [call for call in calls if call[:2] == ["winget", "upgrade"]]
    assert len([call for call in calls if call[:2] == ["winget", "show"]]) == 1


def test_winget_repeated_access_denied_guides_diagnosis_without_assuming_a_holder(mise, monkeypatch, caplog) -> None:
    calls, responses, _config = mise
    responses["candidate"] = "2026.11.1"
    # Windowsでの報告出力から削除時の診断を抜粋し、パスを短縮した。
    responses[
        "upgrade --id jdx.mise --exact --accept-package-agreements --accept-source-agreements --disable-interactivity"
    ] = subprocess.CompletedProcess([], 0x8A150003, 'remove_all: Access is denied.: "C:\\mise"', "")
    monkeypatch.setattr(setup_mise_common, "is_windows", lambda: True)
    monkeypatch.setattr(setup_mise, "find_mise_binary", lambda: Path(r"C:\Microsoft\WinGet\Links\mise.exe"))
    setup_mise.update()
    assert any(call[:2] == ["winget", "upgrade"] for call in calls)
    assert "ターミナルやエディターを終了" in caplog.text
    assert "remove_all: Access is denied" in caplog.text
    assert "同じ拒否が続く場合" in caplog.text
    assert "`update-dotfiles logs`で拒否された配置先と本体の終了結果" in caplog.text
    assert "非昇格のPowerShell" in caplog.text
    assert "Get-Process -Name mise -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Path" in caplog.text
    assert "表示されたパスが拒否された配置先の配下なら、使用元の通常終了を待つ" in caplog.text
    assert "パスが確認できなくても占有がないとは限らない" in caplog.text
    assert "使用元を確認できないか拒否が続く場合" in caplog.text
    assert "配置先とWinGetの出力を調査用に残す" in caplog.text
    assert any(call[1:2] == ["install"] for call in calls)


def test_install_privilege_failure_preserves_error_and_guides_developer_mode(mise, caplog) -> None:
    _calls, responses, _config = mise
    responses["install"] = subprocess.CompletedProcess(
        [],
        1,
        "",
        "mise ERROR failed to extract google-cloud-sdk-590.0.1-windows-x86_64-bundled-python.zip: "
        "クライアントは要求された特権を保有していません。 (os error 1314)",
    )
    setup_mise.update()
    assert "開発者モード" in caplog.text
    assert "os error 1314" in caplog.text
    assert "ネットワーク到達" not in caplog.text
    # 失敗を成功として記録すると、次回の再試行が省かれる。
    assert not post_apply_cache.record_path("mise-tools").exists()


@pytest.mark.windows
@pytest.mark.parametrize("existing", [None, "usable", "empty"])
def test_windows_update_keeps_other_tools_and_retries_gcloud_only_after_privilege_returns(
    mise, monkeypatch: pytest.MonkeyPatch, caplog, existing: str | None
) -> None:
    calls, responses, config = mise
    monkeypatch.setattr(setup_mise_common, "is_windows", lambda: True)
    monkeypatch.setattr(setup_mise.setup_mise_tools, "ensure_windows_user_path_has_shims", lambda: False)
    monkeypatch.setattr(setup_mise_gcloud.platform, "machine", lambda: "AMD64")
    monkeypatch.setenv("MISE_ENABLE_TOOLS", "node,gcloud")
    data = Path(os.environ["MISE_DATA_DIR"])
    node = {"installed": True, "version": "24", "install_path": str(data / "installs/node/24"), "source": {"path": str(config)}}
    old = {"installed": True, "version": "590", "install_path": str(data / "installs/gcloud/590"), "source": None}
    monkeypatch.setenv("PATH", str(data / "shims"))
    for entry in (node, old) if existing == "usable" else (node,):
        (Path(str(entry["install_path"])) / "bin").mkdir(parents=True)
    if existing == "empty":
        Path(str(old["install_path"])).mkdir(parents=True)
    request = {"installed": False, "version": "594", "source": {"path": str(config)}}
    inventory = {"node": [node], "gcloud": [old, request] if existing else [request]}
    responses["ls --json"] = subprocess.CompletedProcess([], 0, json.dumps(inventory), "")
    blocked = True
    attempts = []

    class PrivilegeNotHeld(OSError):
        winerror = 1314

    def link(path: Path, target: str, **_kwargs: Any) -> None:
        assert path.is_relative_to(data)
        assert (path.parent / target).exists()
        attempts.append(path)
        if blocked:
            raise PrivilegeNotHeld("privilege not held")

    monkeypatch.setattr(Path, "symlink_to", link)
    for _ in range(2):
        calls.clear()
        responses["environment"].clear()
        assert setup_mise.update().failure is None
        commands = [(command[1:], env) for command, env in zip(calls, responses["environment"], strict=True)]
        assert [(argv, env["MISE_ENABLE_TOOLS"], env["MISE_LOCKED"]) for argv, env in commands if argv[:1] == ["install"]] == [
            (["install"], "node", "1"),
        ]
        assert any(argv == ["prune", "-y", "--tools", "node"] and "MISE_ENABLE_TOOLS" not in env for argv, env in commands)
        assert not post_apply_cache.record_path("mise-tools").exists()

    assert len(attempts) == 2 and all(not attempt.parent.exists() for attempt in attempts)
    status = {
        None: "miseでは未導入のまま",
        "usable": "miseで導入済みの590を保持",
        "empty": "導入先が空の590だけがあり、miseのgcloudは使えない",
    }
    assert status[existing] in caplog.text
    assert ("mise exec gcloud@590 -- gcloud --version" in caplog.text) is (existing == "usable")
    assert ("シンボリックリンクを作れるようにすると" in caplog.text) is (existing != "usable")
    assert "組織管理端末" in caplog.text
    blocked = False
    calls.clear()
    responses["environment"].clear()
    assert setup_mise.update().failure is None
    assert any(
        command[1:] == ["install"] and "MISE_ENABLE_TOOLS" not in env and env["MISE_LOCKED"] == "1"
        for command, env in zip(calls, responses["environment"], strict=True)
    )
    assert post_apply_cache.record_path("mise-tools").exists()


@pytest.mark.parametrize("works", [False, True])
def test_gcloud_outside_mise_needs_no_guidance_only_when_it_works(
    mise, monkeypatch: pytest.MonkeyPatch, caplog, tmp_path: Path, works: bool
) -> None:
    _calls, responses, config = mise
    monkeypatch.setattr(setup_mise_common, "is_windows", lambda: True)
    monkeypatch.setattr(setup_mise_gcloud.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(setup_mise_gcloud, "_lacks_symlink_privilege", lambda: True)
    request = {"installed": False, "version": "594", "source": {"path": str(config)}}
    responses["ls --json"] = subprocess.CompletedProcess([], 0, json.dumps({"gcloud": [request]}), "")
    shims, outside = Path(os.environ["MISE_DATA_DIR"]) / "shims", tmp_path / "google-cloud-sdk" / "bin"
    outside.mkdir(parents=True)
    for directory in (shims, outside):
        executable = directory / ("gcloud.exe" if os.name == "nt" else "gcloud")
        executable.write_bytes(b"")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(shims), str(outside))))
    started: list[Path] = []

    def is_usable(launcher: Path, *, tag: str) -> bool:
        del tag
        started.append(launcher.parent)
        return works

    monkeypatch.setattr(setup_mise_gcloud.setup_cli_common, "is_usable", is_usable)

    skipped = setup_mise_gcloud.skip_install(tmp_path / "mise", cwd=None)

    assert skipped is not None and "gcloud" not in skipped.enabled_tools
    assert started == [outside]
    assert any(record.levelname == "WARNING" for record in caplog.records) is not works

    caplog.clear()
    assert setup_mise_gcloud.skip_install(tmp_path / "mise", cwd=None, announce=False) == skipped
    assert not caplog.records


def test_empty_install_directory_is_not_an_installed_version(mise, tmp_path: Path) -> None:
    """展開に失敗して空の導入先が残っても、使える古い版を残し、新しい版は未導入として扱う。  pyfltr: allow-comment"""
    _calls, responses, _config = mise
    empty, usable = tmp_path / "594", tmp_path / "592"
    empty.mkdir()
    (usable / "bin").mkdir(parents=True)
    new = {"version": "594", "installed": True, "install_path": str(empty)}
    old = {"version": "592", "installed": True, "install_path": str(usable)}
    responses["ls --current --json"] = subprocess.CompletedProcess([], 0, json.dumps({"gcloud": [new]}), "")
    responses["ls --installed --json"] = subprocess.CompletedProcess([], 0, json.dumps({"gcloud": [old, new]}), "")

    missing = setup_mise.setup_mise_tools.missing_tools(tmp_path / "mise", cwd=None)

    assert missing is not None and missing.outdated == {"gcloud": ["592"]}
    assert setup_mise.setup_mise_tools.prune_arguments(tmp_path / "mise") == ["prune", "-y", "--configs"]


@pytest.mark.parametrize("change", ["config", "lock", "installed", "shim"])
def test_mise_reuses_only_unchanged_success(mise, change: str) -> None:
    calls, responses, config = mise
    setup_mise.update()
    calls.clear()
    setup_mise.update()
    assert not [call for call in calls if call[1] in {"install", "prune", "reshim"}]
    if change == "config":
        original = config.stat()
        config.write_text('[tools]\nnode = "25"\n', encoding="utf-8")
        os.utime(config, ns=(original.st_atime_ns, original.st_mtime_ns))
    elif change == "lock":
        (config.parent / "mise.lock").write_text("version=1", encoding="utf-8")
    elif change == "installed":
        responses["installed"] = "25"
    else:
        (Path(os.environ["MISE_DATA_DIR"]) / "shims" / "orphan").write_bytes(b"orphan")
    calls.clear()
    setup_mise.update()
    assert [call for call in calls if call[1] == "install"]
    assert [call for call in calls if call[1] == "prune"]
    assert [call for call in calls if call[1] == "reshim"]


def test_claude_content_match_skips_install_but_reflects_source_edits(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "repo"
    source = root / "sample"
    (source / ".claude-plugin").mkdir(parents=True)
    (source / ".claude-plugin/plugin.json").write_text('{"name":"sample","version":"1"}', encoding="utf-8")
    (source / "skill.md").write_text("原本", encoding="utf-8")
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin/marketplace.json").write_text(
        json.dumps({"plugins": [{"name": "sample", "version": "1", "source": "./sample"}]}), encoding="utf-8"
    )
    installed = tmp_path / "plugins/installed_plugins.json"
    cache = installed.parent / "cache/ak110-dotfiles/sample/1"
    shutil.copytree(source, cache)
    installed.write_text(
        json.dumps({"plugins": {"sample@ak110-dotfiles": [{"scope": "user", "version": "1", "installPath": str(cache)}]}}),
        encoding="utf-8",
    )
    settings = tmp_path / "settings.json"
    settings.write_text('{"enabledPlugins":{"sample@ak110-dotfiles":true}}', encoding="utf-8")
    monkeypatch.setattr(claude_common, "INSTALLED_PLUGINS_PATH", installed)
    monkeypatch.setattr(claude_common, "SETTINGS_JSON_PATH", settings)
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: root)
    monkeypatch.setattr(common, "resolve_executable", lambda *args, **kwargs: Path("cli"))
    monkeypatch.setattr(claude_marketplace, "ensure_marketplace", lambda: True)
    monkeypatch.setattr(external_pstack, "run", lambda _listing: False)
    monkeypatch.setattr(claude_marketplace, "is_directory_type_registered", lambda: True)
    monkeypatch.setattr(claude_plugin_references, "scan", lambda: [])
    calls: list[list[str]] = []

    def run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:2] == ["plugin", "install"]:
            shutil.copytree(source, cache, dirs_exist_ok=True)
        return subprocess.CompletedProcess(args, 0, "[]", "")

    monkeypatch.setattr(claude_common, "run_claude", run)
    assert not install_claude_plugins.run().changed
    assert not [call for call in calls if call[:2] == ["plugin", "install"]]
    (cache / ".venv").mkdir()
    assert install_claude_plugins.run().changed
    assert not (cache / ".venv").exists()
    assert not [call for call in calls if call[:2] == ["plugin", "install"]]
    (source / "skill.md").write_text("編集", encoding="utf-8")
    assert install_claude_plugins.run().changed
    assert (cache / "skill.md").read_text(encoding="utf-8") == "編集"
    (cache / "skill.md").unlink()
    assert install_claude_plugins.run().changed
    assert (cache / "skill.md").is_file()


def test_warmup_rechecks_code_and_dependencies(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(
        warmup_agents_server.config_settings,
        "load_config_strict",
        lambda: {"repositories": json.dumps({"github.com/ak110/dotfiles": {"path": str(tmp_path), "edit": "allow"}})},
    )
    project = tmp_path / "agent-toolkit"
    script = project / "agent_toolkit" / "agents_server_mcp.py"
    script.parent.mkdir(parents=True)
    script.write_text("# MCP", encoding="utf-8")
    commands = [["python", str(script), "--project", str(project), str(script)]]
    monkeypatch.setattr(warmup_agents_server, "_targets", lambda: [script])

    def prepare(targets, **_kwargs):
        assert targets() == [script]
        return plugin_warmup.PreparedTargets(commands)

    monkeypatch.setattr(plugin_warmup, "prepare_targets", prepare)
    startup: list[list[str]] = []
    dependency_ok = True

    async def dependency(command):
        return plugin_warmup.CommandOutcome(command, subprocess.CompletedProcess(command, 0 if dependency_ok else 1, "", ""), 0)

    async def check(command):
        startup.append(command)

        return warmup_agents_server._StartupOutcome(True, "ok")  # noqa: SLF001

    monkeypatch.setattr(plugin_warmup, "check_command", dependency)
    monkeypatch.setattr(warmup_agents_server, "_check_startup", check)
    assert warmup_agents_server.run().failure is None
    monkeypatch.setenv("UPDATE_DOTFILES_RUN_ID", "next-update")
    assert warmup_agents_server.run().failure is None
    assert len(startup) == 1
    script.write_text("# changed", encoding="utf-8")
    assert warmup_agents_server.run().failure is None
    assert len(startup) == 2
    dependency_ok = False
    post_apply_cache.record_path("agents-server-startup").unlink()
    outcome = warmup_agents_server.run()
    assert outcome.failure and "--check-dependencies" in outcome.failure and "exit 1" in outcome.failure
    assert not post_apply_cache.record_path("agents-server-startup").exists()


def test_untrusted_codex_hook_explains_user_operations(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "repo"
    manifest = root / ".agents/plugins/marketplace.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps(
            {
                "name": "ak110-dotfiles",
                "plugins": [
                    {"name": name, "source": {"source": "local", "path": f"./{name}"}}
                    for name in ("agent-basics", "agent-toolkit")
                ],
            }
        ),
        encoding="utf-8",
    )
    for name in ("agent-basics", "agent-toolkit"):
        plugin = root / name / ".codex-plugin/plugin.json"
        plugin.parent.mkdir(parents=True)
        plugin.write_text(json.dumps({"name": name, "version": "1"}), encoding="utf-8")
    claude_catalog = root / ".claude-plugin/marketplace.json"
    claude_catalog.parent.mkdir()
    catalog = {"plugins": [{"name": "agent-toolkit", "source": "./agent-toolkit"}]}
    claude_catalog.write_text(json.dumps(catalog), encoding="utf-8")
    wrapper = root / "agent-toolkit/scripts/atk-hook"
    wrapper.parent.mkdir()
    wrapper.write_bytes(b"# wrapper")
    (wrapper.parent / "atk-hook.cmd").write_bytes(b"rem wrapper")
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: root)
    monkeypatch.setattr(common, "resolve_executable", lambda *args, **kwargs: Path("codex"))

    def codex(args):
        if args[:3] == ["plugin", "marketplace", "list"]:
            return {"marketplaces": [{"name": "ak110-dotfiles", "root": str(root)}]}
        return {
            "installed": [
                {"pluginId": f"{name}@ak110-dotfiles", "version": "1", "enabled": True}
                for name in ("agent-basics", "agent-toolkit")
            ]
        }

    monkeypatch.setattr(install_codex_plugins, "_codex_json", codex)
    monkeypatch.setattr(
        install_codex_plugins,
        "_hooks_list",
        lambda: {
            "data": [
                {
                    "hooks": [
                        {
                            "pluginId": "agent-toolkit@ak110-dotfiles",
                            "source": "plugin",
                            "enabled": True,
                            "isManaged": False,
                            "trustStatus": "modified",
                        }
                    ]
                }
            ]
        },
    )
    notice = next(notice for notice in install_codex_plugins.run().notices if notice.command == "/hooks")
    assert "Codexの入力欄" in notice.message
    assert "新しいセッション" in notice.message
    assert "エージェント" in notice.message
    assert "自動で再起動" not in notice.message
