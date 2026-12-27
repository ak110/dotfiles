import dataclasses
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from agent_toolkit._common import process_tree

from pytools import post_apply
from pytools._internal import (
    codex_processes,
    common,
    host_roles,
    install_codex_plugins,
    log_format,
    plugin_warmup,
    post_apply_outcome,
)
from pytools._internal.install_codex_plugins_test_helpers import (
    _REAL_CODEX_PROCESSES,
    _SESSION,
    _git_marketplace_config,
    _hook_entry,
    _installed_state,
    _legacy_link,
    _local_marketplace,
    _recording_success,
    _set_json_responses,
)
from pytools._internal.install_codex_plugins_test_helpers import _empty_unused_plugins as _empty_unused_plugins
from pytools._internal.install_codex_plugins_test_helpers import plugin_env_fixture as plugin_env_fixture

from ._test_helpers import ResidentProcesses, _FakeResult


def test_development_catalog_is_not_registered_as_an_install_source(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = plugin_env / ".agents/plugins/marketplace.json"
    catalog = json.loads(manifest.read_text(encoding="utf-8"))
    catalog["name"] = "ak110-dotfiles-development"
    manifest.write_text(json.dumps(catalog), encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_command", lambda args: calls.append(args) or True)

    outcome = install_codex_plugins.run()

    assert not outcome.changed
    assert calls == []
    assert outcome.failure is not None and "開発用マーケットプレイスからの導入を中止" in outcome.failure


def test_marketplace_registered_elsewhere_is_kept_and_reported(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registered = tmp_path / "other-checkout"
    _set_json_responses(monkeypatch, [{"marketplaces": [{"name": "ak110-dotfiles", "root": str(registered)}]}])
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    outcome = install_codex_plugins.run()

    assert not outcome.changed and not calls
    assert outcome.failure is not None and str(registered) in outcome.failure and str(plugin_env) in outcome.failure


def test_source_outside_worktree_is_a_step_failure(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (plugin_env / "agent-toolkit-codex").rename(plugin_env.parent / "outside")
    manifest = plugin_env / ".agents/plugins/marketplace.json"
    catalog = json.loads(manifest.read_text(encoding="utf-8"))
    catalog["plugins"][0]["source"]["path"] = "../outside"
    manifest.write_text(json.dumps(catalog), encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    outcome = install_codex_plugins.run()

    assert not outcome.changed and not calls
    assert outcome.failure is not None and "マニフェストが不正" in outcome.failure


@pytest.mark.parametrize(
    ("listed", "command"),
    [
        ((1, ""), "codex plugin marketplace list --json"),
        ((0, "not json"), "codex plugin marketplace list --json"),
        ((0, '{"marketplaces": []}'), "codex plugin marketplace add "),
    ],
    ids=["list-fails", "not-json", "add-fails"],
)
def test_marketplace_failure_is_reported_with_the_next_action(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    listed: tuple[int, str],
    command: str,
) -> None:
    def run_subprocess(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        returncode, stdout = listed if cmd[1:4] == ["plugin", "marketplace", "list"] else (1, "")
        return subprocess.CompletedProcess(cmd, returncode, stdout, "")

    monkeypatch.setattr(common, "run_subprocess", run_subprocess)

    outcome = install_codex_plugins.run()

    assert not outcome.changed
    assert outcome.failure is not None and command in outcome.failure
    assert outcome.next_action is not None and "update-dotfilesを再実行" in outcome.next_action


def test_empty_codex_home_updates_default_directory(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: plugin_env.parent)
    monkeypatch.setenv("CODEX_HOME", "")
    legacy = _legacy_link(plugin_env)
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])

    assert install_codex_plugins.run().changed
    assert not legacy.is_symlink()


def test_registers_and_installs_with_official_cli(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_roles, "is_linux_server", lambda: True)
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: (_SESSION,))
    destination = _legacy_link(plugin_env)
    cache_entry = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.2"
    cache_entry.mkdir(parents=True)
    (cache_entry / "marker").write_text("keep", encoding="utf-8")
    calls: list[list[str]] = []
    _set_json_responses(
        monkeypatch,
        [
            {"marketplaces": []},
            {"installed": []},
            _installed_state(),
        ],
    )

    def command(args: list[str]) -> bool:
        calls.append(args)
        if args[:2] == ["plugin", "add"]:
            shutil.rmtree(cache_entry, ignore_errors=True)
        return True

    monkeypatch.setattr(install_codex_plugins, "_command", command)

    outcome = install_codex_plugins.run()

    assert outcome.changed is True
    assert [notice.command for notice in outcome.notices] == ["/hooks"]
    assert ["plugin", "marketplace", "add", str(plugin_env)] in calls
    assert ["plugin", "add", "agent-toolkit@ak110-dotfiles"] in calls
    assert not destination.exists()
    assert (cache_entry / "marker").read_text(encoding="utf-8") == "keep"


def test_first_hook_transition_preserves_previous_cache(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = install_codex_plugins._hook_bin() / "atk-hook"
    wrapper.unlink()
    previous = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.2"
    previous.mkdir(parents=True)
    (previous / "hook.py").write_text("previous", encoding="utf-8")
    _set_json_responses(
        monkeypatch,
        [_local_marketplace(plugin_env), _installed_state(version="1.2.2"), _installed_state()],
    )

    def command(args: list[str]) -> bool:
        if args[:2] == ["plugin", "add"]:
            assert wrapper.read_text(encoding="utf-8") == "hook wrapper"
            shutil.rmtree(previous, ignore_errors=True)
        return True

    monkeypatch.setattr(install_codex_plugins, "_command", command)

    outcome = install_codex_plugins.run()

    assert outcome.changed is True
    assert (previous / "hook.py").read_text(encoding="utf-8") == "previous"


@pytest.mark.parametrize(
    ("old_version", "first_transition"),
    [
        ("1.2.2", False),
        ("1.2.2", True),
    ],
)
def test_running_codex_updates_and_preserves_previous_caches(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_version: str,
    first_transition: bool,
) -> None:
    cache = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit"
    older = cache / "1.2.1"
    (older / "skills/older").mkdir(parents=True)
    (older / "skills/older/SKILL.md").write_text("older skill", encoding="utf-8")
    previous = cache / old_version
    (previous / "skills/coding").mkdir(parents=True)
    (previous / "skills/coding/SKILL.md").write_text("old skill", encoding="utf-8")
    (previous / "agent_toolkit").mkdir(exist_ok=True)
    (previous / "agent_toolkit/agents_server_mcp.py").write_text("old mcp", encoding="utf-8")
    if first_transition:
        (install_codex_plugins._hook_bin() / "atk-hook").unlink()
    current: dict[str, Any] = {"version": old_version, "enabled": True}
    calls: list[list[str]] = []
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: (_SESSION,))

    def codex_json(args: list[str]) -> dict[str, Any]:
        return _local_marketplace(plugin_env) if args[1] == "marketplace" else _installed_state(**current)

    def command(args: list[str]) -> bool:
        calls.append(args)
        if args[:2] == ["plugin", "add"]:
            shutil.rmtree(cache)
            latest = cache / "1.2.3"
            (latest / "agent_toolkit").mkdir(parents=True, exist_ok=True)
            (latest / "agent_toolkit/hook.py").write_text("new hook", encoding="utf-8")
            (latest / "agent_toolkit/agents_server_mcp.py").write_text("new mcp", encoding="utf-8")
            (latest / "skills/coding").mkdir(parents=True, exist_ok=True)
            (latest / "skills/coding/SKILL.md").write_text("new skill", encoding="utf-8")
            current.update(version="1.2.3", enabled=True)
        return True

    def run_subprocess(args: list[str], **_kwargs: object) -> _FakeResult:
        assert args[1:] == ["plugin", "list", "--json", "--marketplace", "ak110-dotfiles"]
        if current["version"] == "1.2.3":
            shutil.rmtree(older, ignore_errors=True)
            if old_version != "1.2.3":
                shutil.rmtree(previous, ignore_errors=True)
        return _FakeResult(stdout=json.dumps(_installed_state(**current)))

    monkeypatch.setattr(install_codex_plugins, "_codex_json", codex_json)
    monkeypatch.setattr(install_codex_plugins, "_command", command)
    monkeypatch.setattr(common, "run_subprocess", run_subprocess)

    outcome = install_codex_plugins.run()
    assert outcome.changed is True
    assert calls.count(["plugin", "add", "agent-toolkit@ak110-dotfiles"]) == 1
    assert current == {"version": "1.2.3", "enabled": True}
    assert (older / "skills/older/SKILL.md").read_text(encoding="utf-8") == "older skill"
    if old_version != "1.2.3":
        assert (previous / "skills/coding/SKILL.md").read_text(encoding="utf-8") == "old skill"
        assert (previous / "agent_toolkit/agents_server_mcp.py").read_text(encoding="utf-8") == "old mcp"
    latest = cache / "1.2.3"
    assert (latest / "skills/coding/SKILL.md").read_text(encoding="utf-8") == "new skill"
    assert (latest / "agent_toolkit/agents_server_mcp.py").read_text(encoding="utf-8") == "new mcp"
    assert (
        plugin_warmup.codex_plugin_script(
            plugin_id="agent-toolkit@ak110-dotfiles",
            plugin_name="agent-toolkit",
            relative_path=Path("agent_toolkit/agents_server_mcp.py"),
            tag="test",
        )
        == latest / "agent_toolkit/agents_server_mcp.py"
    )


@pytest.mark.skipif(sys.platform != "linux", reason="実行名をシンボリックリンクで与える常駐プロセスはLinuxで起動する")
def test_running_codex_session_updates_without_removing_old_cache(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(codex_processes, "codex_processes", _REAL_CODEX_PROCESSES)
    monkeypatch.setattr(post_apply.sync_report, "REPORT_PATH", tmp_path / "state" / "sync-report.json")
    monkeypatch.setattr(post_apply, "_UPDATE_LOG_PATH", tmp_path / "update-dotfiles.log")
    cache = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit"
    previous = cache / "1.2.2"
    (previous / "agent_toolkit").mkdir(parents=True)
    (previous / "agent_toolkit/hook.py").write_text("old hook", encoding="utf-8")
    (previous / "skills/coding").mkdir(parents=True)
    (previous / "skills/coding/SKILL.md").write_text("old skill", encoding="utf-8")
    current: dict[str, Any] = {"version": "1.2.2", "enabled": True}
    calls: list[list[str]] = []

    def codex_json(args: list[str]) -> dict[str, Any]:
        return _local_marketplace(plugin_env) if args[1] == "marketplace" else _installed_state(**current)

    def command(args: list[str]) -> bool:
        calls.append(args)
        if args[:2] == ["plugin", "add"]:
            shutil.rmtree(previous, ignore_errors=True)
            (cache / "1.2.3/agent_toolkit").mkdir(parents=True, exist_ok=True)
            (cache / "1.2.3/agent_toolkit/hook.py").write_text("new hook", encoding="utf-8")
            current.update(version="1.2.3", enabled=True)
            return True
        return True

    monkeypatch.setattr(install_codex_plugins, "_codex_json", codex_json)
    monkeypatch.setattr(install_codex_plugins, "_command", command)
    steps: list[tuple[str, Callable[[], post_apply_outcome.PostApplyOutcome]]] = [
        ("Codexプラグインのインストール", install_codex_plugins.run)
    ]

    with ResidentProcesses(tmp_path, monkeypatch) as residents:
        residents.start("codex")
        with pytest.raises(SystemExit) as updated_exit:
            post_apply.main(runner=lambda: post_apply.run(steps=steps))
        assert updated_exit.value.code == 0
        assert ["plugin", "add", "agent-toolkit@ak110-dotfiles"] in calls
        assert (previous / "agent_toolkit/hook.py").read_text(encoding="utf-8") == "old hook"
        assert (previous / "skills/coding/SKILL.md").read_text(encoding="utf-8") == "old skill"
        assert current == {"version": "1.2.3", "enabled": True}
        assert (cache / "1.2.3/agent_toolkit/hook.py").read_text(encoding="utf-8") == "new hook"


def test_plugin_update_does_not_query_running_codex(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: pytest.fail("更新時にプロセス一覧を参照しない"))
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2"), _installed_state()])
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    outcome = install_codex_plugins.run()
    assert outcome.changed is True
    assert ["plugin", "add", "agent-toolkit@ak110-dotfiles"] in calls


@pytest.mark.parametrize("enabled", [True, False])
def test_post_apply_update_continues_with_new_warmup_version(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    current: dict[str, Any] = {"version": "1.2.2", "enabled": enabled}
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: (_SESSION,))
    target_script = (
        install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.3/agent_toolkit/agents_server_mcp.py"
    )

    def codex_json(args: list[str]) -> dict[str, Any]:
        return _local_marketplace(plugin_env) if args[1] == "marketplace" else _installed_state(**current)

    def command(args: list[str]) -> bool:
        if args[:2] == ["plugin", "add"]:
            target_script.parent.mkdir(parents=True, exist_ok=True)
            target_script.write_text("new mcp", encoding="utf-8")
            current.update(version="1.2.3", enabled=True)
        return True

    monkeypatch.setattr(install_codex_plugins, "_codex_json", codex_json)
    monkeypatch.setattr(install_codex_plugins, "_command", command)
    monkeypatch.setattr(
        common, "run_subprocess", lambda *_args, **_kwargs: _FakeResult(stdout=json.dumps(_installed_state(**current)))
    )
    reached: list[str] = []
    warmup_targets: list[Path | None] = []

    def record_step(name: str) -> Callable[[], post_apply_outcome.PostApplyOutcome]:
        def run() -> post_apply_outcome.PostApplyOutcome:
            reached.append(name)
            return post_apply_outcome.PostApplyOutcome()

        return run

    def warmup() -> post_apply_outcome.PostApplyOutcome:
        warmup_targets.append(
            plugin_warmup.codex_plugin_script(
                plugin_id="agent-toolkit@ak110-dotfiles",
                plugin_name="agent-toolkit",
                relative_path=Path("agent_toolkit/agents_server_mcp.py"),
                tag="test",
            )
        )
        reached.append("warmup")
        return post_apply_outcome.PostApplyOutcome()

    def install() -> post_apply_outcome.PostApplyOutcome:
        assert "Codex CLI の導入" in reached
        assert "warmup" not in reached
        return install_codex_plugins.run()

    steps = [dataclasses.replace(step, run=record_step(step.name), host_resources=False) for step in post_apply.DEFAULT_STEPS]
    for index, step in enumerate(steps):
        if step.name == "Codexプラグインのインストール":
            steps[index] = dataclasses.replace(step, run=install)
        if step.name == "agents_serverのuv環境ウォームアップ":
            steps[index] = dataclasses.replace(step, run=warmup)
    results, _ = post_apply.run(steps)
    assert all(result.ok for result in results)
    codex_result = next(result for result in results if result.name == "Codexプラグインのインストール")
    assert codex_result.changed is enabled
    assert warmup_targets == [target_script if enabled else None]
    assert current == {"version": "1.2.3" if enabled else "1.2.2", "enabled": enabled}
    assert "Codexプラグインスナップショットの生成" in reached
    assert "Claude Codeプラグインのインストール" in reached
    assert "atk serve の導入設定" in reached


@pytest.mark.parametrize(
    ("before", "case"),
    [
        ({"installed": []}, "未導入"),
        (_installed_state(version="1.2.2"), "バージョン不一致"),
    ],
)
def test_reinstalls_when_state_requires_it(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: dict[str, Any],
    case: str,
) -> None:
    del case
    calls: list[list[str]] = []
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), before, _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))

    outcome = install_codex_plugins.run()

    assert outcome.changed is True
    assert ["plugin", "add", "agent-toolkit@ak110-dotfiles"] in calls
    assert calls.count(["plugin", "add", "agent-toolkit@ak110-dotfiles"]) == 1
    assert [notice.command for notice in outcome.notices] == ["/hooks"]


@pytest.mark.parametrize("version", ["1.2.2", "1.2.3"])
@pytest.mark.parametrize("migrate_marketplace", [False, True])
def test_disabled_plugin_keeps_state_and_cache(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    migrate_marketplace: bool,
) -> None:
    state = _installed_state(version=version, enabled=False)
    marketplace = (
        {"marketplaces": [{"name": "ak110-dotfiles", "root": str(_git_marketplace_config())}]}
        if migrate_marketplace
        else _local_marketplace(plugin_env)
    )
    previous = install_codex_plugins.CODEX_HOME / f"plugins/cache/ak110-dotfiles/agent-toolkit/{version}/disabled.txt"
    previous.parent.mkdir(parents=True, exist_ok=True)
    previous.write_text("disabled cache", encoding="utf-8")
    legacy = _legacy_link(plugin_env)
    calls: list[list[str]] = []

    def codex_json(args: list[str]) -> dict[str, Any]:
        return marketplace if args[1] == "marketplace" else state

    def command(args: list[str]) -> bool:
        calls.append(args)
        if args[:2] == ["plugin", "add"]:
            state.update(_installed_state())
        return True

    monkeypatch.setattr(install_codex_plugins, "_codex_json", codex_json)
    monkeypatch.setattr(install_codex_plugins, "_command", command)
    outcome = install_codex_plugins.run()

    assert state == _installed_state(version=version, enabled=False)
    assert previous.read_text(encoding="utf-8") == "disabled cache"
    assert legacy.is_symlink()
    assert outcome.changed is migrate_marketplace
    assert not outcome.notices
    assert calls == (
        [["plugin", "marketplace", "remove", "ak110-dotfiles"], ["plugin", "marketplace", "add", str(plugin_env)]]
        if migrate_marketplace
        else []
    )


def test_enabled_companion_update_preserves_disabled_plugin(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install_codex_plugins, "_MANAGED_PLUGINS", ("agent-basics", "agent-toolkit"))
    marketplace = plugin_env / ".agents/plugins/marketplace.json"
    data = json.loads(marketplace.read_text(encoding="utf-8"))
    data["plugins"].append({"name": "agent-basics", "source": {"source": "local", "path": "./agent-basics"}})
    marketplace.write_text(json.dumps(data), encoding="utf-8")
    manifest = plugin_env / "agent-basics/.codex-plugin/plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"name": "agent-basics", "version": "1.2.3"}), encoding="utf-8")
    state: dict[str, Any] = _installed_state(version="1.2.2", enabled=False)
    state["installed"].append({"pluginId": "agent-basics@ak110-dotfiles", "version": "1.2.2", "enabled": True})
    previous = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.2/disabled.txt"
    previous.parent.mkdir(parents=True)
    previous.write_text("disabled cache", encoding="utf-8")
    calls: list[list[str]] = []

    def codex_json(args: list[str]) -> dict[str, Any]:
        return _local_marketplace(plugin_env) if args[1] == "marketplace" else state

    def command(args: list[str]) -> bool:
        calls.append(args)
        if args[:2] == ["plugin", "add"]:
            plugin_id = args[2]
            current = next(item for item in state["installed"] if item["pluginId"] == plugin_id)
            current.update(version="1.2.3", enabled=True)
            skill = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-basics/1.2.3/skills/a/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("new skill", encoding="utf-8")
        return True

    monkeypatch.setattr(install_codex_plugins, "_codex_json", codex_json)
    monkeypatch.setattr(install_codex_plugins, "_command", command)
    outcome = install_codex_plugins.run()

    assert outcome.changed
    assert state["installed"] == [
        {"pluginId": "agent-toolkit@ak110-dotfiles", "version": "1.2.2", "enabled": False},
        {"pluginId": "agent-basics@ak110-dotfiles", "version": "1.2.3", "enabled": True},
    ]
    assert calls == [["plugin", "add", "agent-basics@ak110-dotfiles"]]
    assert previous.read_text(encoding="utf-8") == "disabled cache"


def test_same_version_enabled_is_unchanged(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    state = _installed_state()
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), state])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))
    monkeypatch.setattr(
        install_codex_plugins,
        "_hooks_list",
        lambda: {
            "data": [{"cwd": str(plugin_env), "hooks": [_hook_entry(trustStatus="trusted")], "warnings": [], "errors": []}]
        },
    )
    monkeypatch.setattr(
        install_codex_plugins.common,
        "run_subprocess",
        lambda *_args, **_kwargs: pytest.fail("無変更時にデーモンを再起動してはいけない"),
    )

    outcome = install_codex_plugins.run()

    assert outcome.changed is False
    assert not outcome.notices
    assert not calls


def test_running_codex_with_current_plugin_reports_no_deferral(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_roles, "is_linux_server", lambda: True)
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: (_SESSION,))
    monkeypatch.setattr(
        install_codex_plugins,
        "_codex_json",
        lambda args: _local_marketplace(plugin_env) if args[1] == "marketplace" else _installed_state(),
    )
    monkeypatch.setattr(install_codex_plugins, "_command", lambda _args: pytest.fail("差が無い導入へaddを呼ばない"))

    outcome = install_codex_plugins.run()

    assert not [notice for notice in outcome.notices if "を延期しました" in notice.message]


__all__ = ["plugin_env_fixture"]


@pytest.mark.parametrize(
    ("call", "args", "failed_value"),
    [
        (install_codex_plugins._command, ["plugin", "add", "agent-toolkit@ak110-dotfiles"], False),
        (install_codex_plugins._codex_json, ["plugin", "list", "--json", "--marketplace", "ak110-dotfiles"], None),
    ],
)
def test_failed_codex_command_logs_cli_output(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    call: Callable[[list[str]], object],
    args: list[str],
    failed_value: object,
) -> None:
    monkeypatch.setattr(
        common,
        "run_subprocess",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 1, "x" * 3000 + "stdout-tail", "access denied: 2.347.0"),
    )

    with caplog.at_level("INFO"):
        assert call(args) == failed_value

    message = caplog.records[-1].getMessage()
    assert f"exit 1: {' '.join(args)}" in message
    assert "stdout-tail" in message
    assert message.endswith("access denied: 2.347.0")
    assert len(message) < 2200


@pytest.mark.parametrize(
    ("call", "args", "stdout", "operation"),
    [
        (install_codex_plugins._command, ["plugin", "add", "a@b"], "ok", "codex plugin add a@b"),
        (install_codex_plugins._codex_json, ["plugin", "list", "--json", "--marketplace", "b"], "{}", "codex plugin list"),
    ],
)
def test_successful_codex_command_logs_only_its_duration(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    call: Callable[[list[str]], object],
    args: list[str],
    stdout: str,
    operation: str,
) -> None:
    monkeypatch.setattr(common, "run_subprocess", lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, stdout, ""))

    with caplog.at_level("INFO"):
        assert call(args) in (True, {})

    assert [record.getMessage().split("（")[0] for record in caplog.records] == [f"    内訳: {operation}"]
    assert all(log_format.is_log_only(record) for record in caplog.records)


@pytest.mark.parametrize("failure", ["exit", pytest.param("timeout", marks=pytest.mark.real_host), "oserror"])
def test_plugin_add_failure_guides_to_existing_diagnostic(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), {"installed": []}])
    real_command = install_codex_plugins._command
    real_scope = process_tree.process_scope

    def process_scope(cmd: list[str], **kwargs: Any) -> Any:
        if failure == "oserror":
            raise OSError("injected start failure")
        script = "import time; time.sleep(5)" if failure == "timeout" else "import sys; sys.exit(3)"
        return real_scope([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(process_tree, "process_scope", process_scope)
    monkeypatch.setattr(install_codex_plugins, "_TIMEOUT", 0.5)
    monkeypatch.setattr(
        install_codex_plugins, "_command", lambda args: real_command(args) if args[:2] == ["plugin", "add"] else True
    )

    with caplog.at_level("INFO"):
        reason = install_codex_plugins.run().failure

    assert reason is not None and "plugin addに失敗" in reason and "update-dotfiles logs" in reason
    assert "`codex: exit`" not in reason
    assert any(
        record.getMessage().lstrip().startswith("codex: ") and "plugin add agent-toolkit@ak110-dotfiles" in record.getMessage()
        for record in caplog.records
    )


def test_wrapper_replaces_old_file_without_overwriting_it(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = install_codex_plugins._hook_bin() / "atk-hook"
    wrapper.write_bytes(b"old")
    old = wrapper.with_suffix(".old")
    old.hardlink_to(wrapper)
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    assert install_codex_plugins.run().changed
    assert old.read_bytes() == b"old"
    assert wrapper.read_bytes() == (plugin_env / "agent-toolkit/scripts/atk-hook").read_bytes()
    if sys.platform != "win32":
        assert wrapper.stat().st_mode & 0o777 == 0o755


def test_failed_wrapper_write_keeps_previous_version(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = install_codex_plugins._hook_bin() / "atk-hook"
    wrapper.write_bytes(b"old")
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(common, "atomic_write_bytes", lambda *_args, **_kwargs: False)
    with pytest.raises(OSError, match="atk-hook"):
        install_codex_plugins.run()
    assert wrapper.read_bytes() == b"old"
