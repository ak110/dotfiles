import json
import pathlib
import subprocess
import sys
import tomllib
from typing import Any

import pytest

from pytools._internal import claude_plugin_references, codex_processes, common, install_codex_plugins

_CLI = r"""
import json, pathlib, shutil, sys
root = pathlib.Path(__file__).parent
args = sys.argv[1:]
with (root / "calls").open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\n")
registered = root / "registered"
state_path = root / "state.json"
state = json.loads(state_path.read_text()) if state_path.exists() else {}
if args[:3] == ["plugin", "marketplace", "list"]:
    marketplaces = [{"name": "ak110-dotfiles", "root": str(root / "source")}] if registered.exists() else []
    print(json.dumps({"marketplaces": marketplaces}))
elif args[:3] == ["plugin", "marketplace", "add"]:
    registered.touch()
elif args[:2] == ["plugin", "list"]:
    # マーケットプレイスを指定しない一覧はリモートカタログへ接続するため、不達の経路を模して失敗させる。
    if "--marketplace" not in args:
        print("Warning: failed to list remote marketplace plugins", file=sys.stderr)
        raise SystemExit(1)
    marketplace = args[args.index("--marketplace") + 1]
    print(json.dumps({"installed": [item for item in state.values() if item["marketplaceName"] == marketplace]}))
elif args[:2] == ["plugin", "add"]:
    assert registered.exists(), "マーケットプレイス登録が必要"
    name = args[2].split("@")[0]
    cache = root / "codex/plugins/cache/ak110-dotfiles" / name
    if cache.exists():
        shutil.rmtree(cache)
    fault = (root / "fault").read_text() if (root / "fault").exists() else ""
    if (name, fault) in {("agent-basics", "add"), ("agent-toolkit", "toolkit-add")}:
        raise SystemExit(9)
    version = "1.0.0" if name == "agent-basics" else "1.2.3"
    installed_version = "9.9.9" if name == "agent-basics" and fault == "version" else version
    state[name] = {
        "pluginId": args[2], "name": name, "marketplaceName": "ak110-dotfiles",
        "version": installed_version, "enabled": fault != "enabled",
    }
    state_path.write_text(json.dumps(state))
    relative = "skills/writing-standards/SKILL.md" if name == "agent-basics" else "agent_toolkit/hook.py"
    resource = cache / version / relative
    if name != "agent-basics" or fault != "skills":
        resource.parent.mkdir(parents=True)
        resource.write_text("# 配布実体\n")
else:
    raise SystemExit(1)
"""


@pytest.fixture(name="codex_fixture")
def _codex_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(install_codex_plugins.external_web_guidance, "run", lambda _host: False)
    root = tmp_path / "source"
    marketplace = root / ".agents/plugins/marketplace.json"
    marketplace.parent.mkdir(parents=True)
    entries = []
    for name, version in (("agent-basics", "1.0.0"), ("agent-toolkit", "1.2.3")):
        manifest = root / name / ".codex-plugin/plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"name": name, "version": version}), encoding="utf-8")
        entries.append({"name": name, "source": {"source": "local", "path": f"./{name}"}})
        old = tmp_path / "codex/plugins/cache/ak110-dotfiles" / name / "0.9.0/marker"
        old.parent.mkdir(parents=True)
        old.write_text("旧バージョン", encoding="utf-8")
    marketplace.write_text(json.dumps({"name": "ak110-dotfiles", "plugins": entries}), encoding="utf-8")
    claude_catalog = root / ".claude-plugin/marketplace.json"
    claude_catalog.parent.mkdir()
    claude_catalog.write_text(
        json.dumps({"plugins": [{"name": "agent-toolkit", "source": "./agent-toolkit"}]}), encoding="utf-8"
    )
    wrapper = root / "agent-toolkit/scripts/atk-hook"
    wrapper.parent.mkdir()
    wrapper.write_text("# hook wrapper", encoding="utf-8")
    (wrapper.parent / "atk-hook.cmd").write_text("@echo off", encoding="utf-8")
    executable = tmp_path / "codex-cli"
    executable.write_text(f"#!{sys.executable}\n" + _CLI, encoding="utf-8")
    executable.chmod(0o755)
    run_subprocess = common.run_subprocess

    def launch_fake_cli(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str] | None:
        return run_subprocess([sys.executable, *args], **kwargs)

    monkeypatch.setattr(common, "run_subprocess", launch_fake_cli)
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: root)
    monkeypatch.setattr(install_codex_plugins.codex_runtime, "find_runtime_launcher", lambda: executable)
    monkeypatch.setattr(install_codex_plugins, "_UNUSED_PLUGINS", ())
    monkeypatch.setattr(install_codex_plugins, "_hooks_list", lambda: {"data": []})
    monkeypatch.setattr(install_codex_plugins, "_hook_bin", lambda: tmp_path / "bin")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    return tmp_path


@pytest.mark.parametrize("basics_only", [False, True])
def test_run_registers_before_install_and_preserves_both_caches(
    codex_fixture: pathlib.Path, monkeypatch: pytest.MonkeyPatch, basics_only: bool
) -> None:
    if basics_only:
        monkeypatch.setattr(install_codex_plugins, "_MANAGED_PLUGINS", ("agent-basics",))
    outcome = install_codex_plugins.run()
    assert outcome.changed
    assert not outcome.notices
    calls = [json.loads(line) for line in (codex_fixture / "calls").read_text().splitlines()]
    adds = [args[2] for args in calls if args[:2] == ["plugin", "add"]]
    assert adds == (
        ["agent-basics@ak110-dotfiles"] if basics_only else ["agent-basics@ak110-dotfiles", "agent-toolkit@ak110-dotfiles"]
    )
    assert calls.index(["plugin", "marketplace", "add", str(codex_fixture / "source")]) < calls.index(
        ["plugin", "add", adds[0]]
    )
    assert (codex_fixture / "codex/plugins/cache/ak110-dotfiles/agent-basics/1.0.0/skills/writing-standards/SKILL.md").is_file()
    for name in ("agent-basics", "agent-toolkit"):
        assert (codex_fixture / "codex/plugins/cache/ak110-dotfiles" / name / "0.9.0/marker").read_text() == "旧バージョン"
    if basics_only:
        assert not (codex_fixture / "bin").exists()


def test_account_copies_of_installed_plugins_are_disabled_on_this_host(codex_fixture: pathlib.Path) -> None:
    home = codex_fixture / "codex"
    cache = home / "plugins/cache"
    for name in (
        "created-by-me-remote/agent-basics",
        "created-by-me-remote/agent-toolkit",
        "workspace-remote/agent-basics",
        "workspace-remote/unrelated",
    ):
        (cache / name / "0.8.0").mkdir(parents=True)
        (cache / name / ".codex-remote-plugin-install.json").write_text("{}", encoding="utf-8")
    (cache / "other-local/agent-basics/0.8.0").mkdir(parents=True)
    config = home / "config.toml"
    config.write_text('[plugins."agent-basics@workspace-remote"]\nenabled = true # 自分で選んだ\n', encoding="utf-8")

    assert install_codex_plugins.run().changed

    text = config.read_text(encoding="utf-8")
    assert "自分で選んだ" in text
    assert tomllib.loads(text)["plugins"] == {
        "agent-basics@workspace-remote": {"enabled": True},
        "agent-basics@created-by-me-remote": {"enabled": False},
        "agent-toolkit@created-by-me-remote": {"enabled": False},
    }
    assert (cache / "created-by-me-remote/agent-basics/0.8.0").is_dir()
    assert not install_codex_plugins.run().changed
    assert config.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("candidates", [None, 0, 1, 2])
def test_update_shares_process_scans_and_plugin_lists(
    codex_fixture: pathlib.Path, monkeypatch: pytest.MonkeyPatch, candidates: int | None
) -> None:
    scans: list[str] = []

    def running() -> tuple[()]:
        scans.append("codex")
        return ()

    def references() -> tuple[()]:
        scans.append("references")
        return ()

    monkeypatch.setattr(codex_processes, "codex_processes", running)
    monkeypatch.setattr(claude_plugin_references, "scan", references)
    if candidates is not None:
        for index, plugin in enumerate(("agent-basics", "agent-toolkit")):
            for version in ("0.9.1", "0.9.2", "2.0.0" if index < candidates else "0.9.3"):
                (codex_fixture / "codex/plugins/cache/ak110-dotfiles" / plugin / version).mkdir()
    monkeypatch.setattr(install_codex_plugins, "_UNUSED_PLUGINS", ("compact-plus@compact-plus",))
    outcome = install_codex_plugins.run()
    assert outcome.changed
    calls = [json.loads(line) for line in (codex_fixture / "calls").read_text().splitlines()]
    lists = [args for args in calls if args[:2] == ["plugin", "list"]]
    assert lists == [["plugin", "list", "--json", "--marketplace", "ak110-dotfiles"]] * 2
    assert calls[-1] == lists[-1]
    assert not outcome.failure
    assert sorted(scans) == (["codex", "references"] if candidates is not None else [])
    assert not list((codex_fixture / "codex/plugins/cache/ak110-dotfiles").glob("*/2.0.0"))


@pytest.mark.parametrize("fault", ["add", "version", "enabled", "skills"])
@pytest.mark.parametrize("registered", [False, True])
def test_run_detects_invalid_basics_and_keeps_previous_cache(codex_fixture: pathlib.Path, fault: str, registered: bool) -> None:
    if registered:
        (codex_fixture / "registered").touch()
    (codex_fixture / "fault").write_text(fault)
    outcome = install_codex_plugins.run()
    assert (codex_fixture / "registered").exists()
    assert outcome.changed is (not registered or fault != "add")
    assert (
        codex_fixture / "codex/plugins/cache/ak110-dotfiles/agent-basics/1.0.0/skills/writing-standards/SKILL.md"
    ).is_file() is (fault in {"version", "enabled"})
    calls = [json.loads(line) for line in (codex_fixture / "calls").read_text().splitlines()]
    assert outcome.failure
    assert (["plugin", "add", "agent-toolkit@ak110-dotfiles"] in calls) is (fault in {"version", "enabled"})
    assert (codex_fixture / "codex/plugins/cache/ak110-dotfiles/agent-basics/0.9.0/marker").read_text() == "旧バージョン"


@pytest.mark.parametrize("install_basics,missing_wrapper", [(True, False), (False, True), (False, False)])
def test_toolkit_failure_reports_completed_changes(
    codex_fixture: pathlib.Path, monkeypatch: pytest.MonkeyPatch, install_basics: bool, missing_wrapper: bool
) -> None:
    (codex_fixture / "registered").touch()
    (codex_fixture / "fault").write_text("toolkit-add")
    if not install_basics:
        monkeypatch.setattr(install_codex_plugins, "_MANAGED_PLUGINS", ("agent-toolkit",))
    if not missing_wrapper:
        install_codex_plugins._install_hook_wrapper(codex_fixture / "source")

    outcome = install_codex_plugins.run()

    assert (codex_fixture / "bin/atk-hook").read_bytes() == b"# hook wrapper"
    assert (
        codex_fixture / "codex/plugins/cache/ak110-dotfiles/agent-basics/1.0.0/skills/writing-standards/SKILL.md"
    ).is_file() is install_basics
    assert not (codex_fixture / "codex/plugins/cache/ak110-dotfiles/agent-toolkit/1.2.3").exists()
    assert outcome.changed is (install_basics or missing_wrapper)
