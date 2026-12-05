"""pytools._internal.install_claude_plugins の自動管理機構のテスト。

`compute_recommended_commands` (install/enable 推奨) と
自動 disable 機構を `run()` 経由で検証する。
また、`run()` 末尾で推奨コマンドが算出され戻り値経由で取り出せること、
自動 disable が発火する経路、および外部 marketplace 向けの自動 install/enable
CLI が発行されないことも合わせて検証する。
"""

import json
import pathlib

import pytest

from pytools._internal import claude_common as _claude_common
from pytools._internal import claude_marketplace as _claude_marketplace
from pytools._internal import claude_plugin_settings
from pytools._internal import common as _common
from pytools._internal import install_claude_plugins as _install_claude_plugins

from ._test_helpers import _FakeResult, command_matches, make_installed_two_plugin_fake
from ._test_helpers import _isolate_plugin_cleanup as _isolate_plugin_cleanup  # pylint: disable=useless-import-alias

_REAL_REMOVE_UNUSED_PLUGINS = _install_claude_plugins._remove_unused_plugins  # noqa: SLF001  # pylint: disable=protected-access
_REAL_LIST_PLUGINS = _claude_common.list_plugins


_ENABLE_TARGET = "typescript-lsp@claude-plugins-official"
_DISABLE_TARGET = "serena@claude-plugins-official"


@pytest.mark.parametrize(
    "enabled_map,expected",
    [
        pytest.param({}, "install", id="missing-and-unlisted"),
        pytest.param({_ENABLE_TARGET: False}, "enable", id="explicitly-disabled"),
        pytest.param({_ENABLE_TARGET: True}, None, id="enabled"),
    ],
)
def test_recommended_commands_follow_installed_and_enabled_state(
    monkeypatch: pytest.MonkeyPatch, enabled_map: dict[str, bool], expected: str | None
):
    monkeypatch.setattr(_install_claude_plugins, "_AUTO_ENABLED_PLUGIN_IDS", frozenset({_ENABLE_TARGET}))
    monkeypatch.setattr(_install_claude_plugins, "_AUTO_DISABLED_PLUGIN_IDS", frozenset())
    raw_data = [] if expected == "install" else [{"id": _ENABLE_TARGET, "scope": "user", "version": "1.0.0"}]
    result = _install_claude_plugins.compute_recommended_commands(raw_data, enabled_map)
    assert result == ([f"claude plugin {expected} {_ENABLE_TARGET} --scope=user"] if expected else [])


def test_installed_plugin_without_settings_entry_is_not_recommended(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_install_claude_plugins, "_AUTO_ENABLED_PLUGIN_IDS", frozenset({_ENABLE_TARGET}))
    monkeypatch.setattr(_install_claude_plugins, "_AUTO_DISABLED_PLUGIN_IDS", frozenset())
    raw_data = [{"id": _ENABLE_TARGET, "scope": "user", "version": "1.0.0"}]
    assert not _install_claude_plugins.compute_recommended_commands(raw_data, {})


@pytest.mark.parametrize(
    "installed,enabled_map,disable_returncode,changed,disable_issued",
    [
        pytest.param(True, {_DISABLE_TARGET: True}, 0, True, True, id="enabled-is-disabled"),
        pytest.param(True, None, 0, True, True, id="no-settings-counts-as-enabled"),
        pytest.param(True, {_DISABLE_TARGET: False}, 0, False, False, id="already-disabled"),
        pytest.param(False, {}, 0, False, False, id="not-installed"),
        pytest.param(True, {_DISABLE_TARGET: True}, 1, False, True, id="cli-failure-does-not-raise"),
    ],
)
def test_run_disables_installed_and_enabled_auto_disabled_plugin(
    monkeypatch: pytest.MonkeyPatch,
    installed: bool,
    enabled_map: dict[str, bool] | None,
    disable_returncode: int,
    changed: bool,
    disable_issued: bool,
):
    monkeypatch.setattr(_common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name))
    monkeypatch.setattr(_install_claude_plugins, "_read_target_info", lambda _root: ({}, {"deprecated-sentinel"}))
    monkeypatch.setattr(_install_claude_plugins, "_read_installed_plugins_from_file", lambda: None)
    monkeypatch.setattr(_claude_marketplace, "_check_marketplace_from_file", lambda: None)  # noqa: SLF001  # pylint: disable=protected-access
    monkeypatch.setattr(_claude_marketplace, "is_directory_type_registered", lambda: False)
    monkeypatch.setattr(_install_claude_plugins, "_AUTO_DISABLED_PLUGIN_IDS", frozenset({_DISABLE_TARGET}))
    monkeypatch.setattr(_install_claude_plugins, "_AUTO_ENABLED_PLUGIN_IDS", frozenset())
    monkeypatch.setattr(claude_plugin_settings, "read_enabled_plugins", lambda: enabled_map or {})
    raw_list = [{"id": _DISABLE_TARGET, "scope": "user", "version": "1.0.0"}] if installed else []
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):  # noqa: ANN001
        calls.append(cmd)
        if command_matches(cmd, ["claude", "plugin", "list"]):
            return _FakeResult(returncode=0, stdout=json.dumps(raw_list))
        if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
            return _FakeResult(returncode=0, stdout=json.dumps([{"name": _claude_common.MARKETPLACE_NAME}]))
        if command_matches(cmd, ["claude", "plugin", "disable"]):
            return _FakeResult(returncode=disable_returncode, stderr="boom" if disable_returncode else "")
        return _FakeResult(returncode=0)

    monkeypatch.setattr(_common, "run_subprocess", fake_run)
    outcome = _install_claude_plugins.run()
    assert outcome.changed is changed
    assert not outcome.recommendations
    assert (["claude", "plugin", "disable", _DISABLE_TARGET, "--scope=user"] in calls) is disable_issued


class TestRunNoAutomaticStateChange:
    def test_no_state_change_cli_and_recommendations_returned(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(_common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name))
        monkeypatch.setattr(
            _install_claude_plugins,
            "_read_target_info",
            lambda _root: ({"agent-toolkit": "0.2.0", "sample-plugin": "1.0.0"}, set()),
        )
        monkeypatch.setattr(_install_claude_plugins, "_read_installed_plugins_from_file", lambda: None)
        monkeypatch.setattr(_claude_marketplace, "_check_marketplace_from_file", lambda: None)  # noqa: SLF001  # pylint: disable=protected-access  # 引数注入では到達不能（グローバル状態の差し替え）
        monkeypatch.setattr(
            claude_plugin_settings,
            "read_enabled_plugins",
            lambda: {
                "agent-toolkit@ak110-dotfiles": True,
                "sample-plugin@ak110-dotfiles": True,
            },
        )

        target_enable = _ENABLE_TARGET
        monkeypatch.setattr(  # noqa: SLF001 -- グローバル定数のため引数注入では到達不能
            _install_claude_plugins, "_AUTO_ENABLED_PLUGIN_IDS", frozenset({target_enable})
        )
        monkeypatch.setattr(  # noqa: SLF001 -- グローバル定数のため引数注入では到達不能
            _install_claude_plugins, "_AUTO_DISABLED_PLUGIN_IDS", frozenset()
        )

        calls: list[list[str]] = []
        fake_run = make_installed_two_plugin_fake(calls)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        outcome = _install_claude_plugins.run()

        _changed = outcome.changed

        recommendations = list(outcome.recommendations)

        # 自動 enable/disable/install (外部 marketplace 向け) の CLI は発行されない
        install_target_cmd = ["claude", "plugin", "install", target_enable, "--scope=user"]
        for cmd in calls:
            assert cmd[:3] != ["claude", "plugin", "enable"], f"unexpected enable call: {cmd}"
            assert cmd[:3] != ["claude", "plugin", "disable"], f"unexpected disable call: {cmd}"
            assert cmd != install_target_cmd, f"unexpected install call: {cmd}"

        assert recommendations == [f"claude plugin install {target_enable} --scope=user"]


class TestUnusedPlugins:
    """廃止したpluginの削除と、失敗後の管理対象の処理を公開runから検証する。"""

    @pytest.mark.parametrize("installed,registered", [(False, False), (False, True), (True, True)])
    @pytest.mark.parametrize("failed_operation", [None, "uninstall", "remove"])
    def test_removes_only_present_resources_and_continues(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        installed: bool,
        registered: bool,
        failed_operation: str | None,
    ) -> None:
        monkeypatch.setattr(_common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name))
        monkeypatch.setattr(_install_claude_plugins, "_remove_unused_plugins", _REAL_REMOVE_UNUSED_PLUGINS)
        monkeypatch.setattr(_claude_common, "list_plugins", _REAL_LIST_PLUGINS)
        monkeypatch.setattr(_install_claude_plugins, "_read_target_info", lambda _root: ({"dummy": "1.0.0"}, set()))
        monkeypatch.setattr(_install_claude_plugins, "_read_installed_plugins_from_file", lambda: None)
        monkeypatch.setattr(_claude_marketplace, "ensure_marketplace", lambda: True)
        monkeypatch.setattr(_claude_marketplace, "is_directory_type_registered", lambda: False)
        monkeypatch.setattr(_install_claude_plugins, "_auto_disable_plugins", lambda _raw, _enabled: (0, 0))
        monkeypatch.setattr(_install_claude_plugins, "compute_recommended_commands", lambda _raw, _enabled: [])
        monkeypatch.setattr(claude_plugin_settings, "read_enabled_plugins", lambda: {"dummy@ak110-dotfiles": True})
        plugin_ids = {"compact-plus@compact-plus"} if installed else set()
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> _FakeResult:
            calls.append(cmd)
            if command_matches(cmd, ["claude", "plugin", "list"]):
                return _FakeResult(
                    returncode=0,
                    stdout=json.dumps([{"id": name, "scope": "user", "version": "1.0.0"} for name in sorted(plugin_ids)]),
                )
            if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
                return _FakeResult(returncode=0, stdout=json.dumps([{"name": "compact-plus"}] if registered else []))
            if command_matches(cmd, ["claude", "plugin", "uninstall"]):
                if failed_operation == "uninstall":
                    return _FakeResult(returncode=1, stderr="uninstall failed")
                plugin_ids.remove("compact-plus@compact-plus")
            if command_matches(cmd, ["claude", "plugin", "marketplace", "remove"]) and failed_operation == "remove":
                return _FakeResult(returncode=1, stderr="remove failed")
            if command_matches(cmd, ["claude", "plugin", "install"]):
                plugin_ids.add(cmd[3])
            return _FakeResult(returncode=0)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)
        assert _install_claude_plugins.run().changed is True
        uninstall = ["claude", "plugin", "uninstall", "compact-plus@compact-plus", "--scope=user", "--keep-data"]
        remove = ["claude", "plugin", "marketplace", "remove", "compact-plus"]
        assert (uninstall in calls) is installed
        assert (remove in calls) is (registered and not (installed and failed_operation == "uninstall"))
        assert ["claude", "plugin", "install", "dummy@ak110-dotfiles", "--scope=user", "-y"] in calls
        assert not any(
            "compact-plus@compact-plus" in cmd for cmd in calls if command_matches(cmd, ["claude", "plugin", "install"])
        )
        failed = (installed and failed_operation == "uninstall") or (remove in calls and failed_operation == "remove")
        if failed:
            assert "update-dotfilesを再実行する" in caplog.text
            assert f"{failed_operation} failed" in caplog.text
