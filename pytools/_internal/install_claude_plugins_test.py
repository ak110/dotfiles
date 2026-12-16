import json
import pathlib

import pytest

from pytools._internal import claude_common as _claude_common
from pytools._internal import claude_marketplace as _claude_marketplace
from pytools._internal import common as _common
from pytools._internal import install_claude_plugins as _install_claude_plugins

from ._test_helpers import (
    _FakeResult,
    command_matches,
    make_fresh_install_fake,
    plugin_management_response,
)
from ._test_helpers import _isolate_plugin_cleanup as _isolate_plugin_cleanup


class TestExtractPluginVersionMap:
    """`claude plugin list --json` のパース結果が run() の install/update 判定に正しく反映される。

    各形式の出力を ``_read_installed_plugins_from_file`` を None 返しにして CLI フォールバックから
    注入し、実際の install/update/skip 挙動で検証する。
    """

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name))
        monkeypatch.setattr(_install_claude_plugins, "_read_installed_plugins_from_file", lambda: None)
        monkeypatch.setattr(_claude_marketplace, "_check_marketplace_from_file", lambda: None)  # noqa: SLF001  # 引数注入では到達不能（グローバル状態の差し替え）
        monkeypatch.setattr(_claude_marketplace, "is_directory_type_registered", lambda: False)
        monkeypatch.setattr(_install_claude_plugins, "_verify_target_plugins", lambda _targets, _failed, _disabled: None)
        monkeypatch.setattr(_install_claude_plugins, "_auto_disable_plugins", lambda _raw, _enabled: (0, 0))
        monkeypatch.setattr(_install_claude_plugins, "compute_recommended_commands", lambda _raw, _enabled: [])
        # テストを実際の marketplace.json から切り離す
        monkeypatch.setattr(
            _install_claude_plugins,
            "_read_target_info",
            lambda _root: ({"agent-toolkit": "0.2.0"}, set()),
        )

    def test_user_scope_entry_is_installed(self, monkeypatch: pytest.MonkeyPatch):

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            if command_matches(cmd, ["claude", "plugin", "list"]):
                return _FakeResult(
                    returncode=0,
                    stdout=json.dumps(
                        [{"id": "agent-toolkit@ak110-dotfiles", "version": "0.2.0", "scope": "user"}],
                        ensure_ascii=False,
                    ),
                )
            if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
                return _FakeResult(
                    returncode=0,
                    stdout=json.dumps([{"name": _claude_common.MARKETPLACE_NAME}], ensure_ascii=False),
                )
            return _FakeResult(returncode=0)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        changed = _install_claude_plugins.run().changed

        assert changed is False

    def test_project_scope_entry_is_ignored(self, monkeypatch: pytest.MonkeyPatch):
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)
            if command_matches(cmd, ["claude", "plugin", "list"]):
                return _FakeResult(
                    returncode=0,
                    stdout=json.dumps(
                        [{"id": "agent-toolkit@ak110-dotfiles", "version": "0.2.0", "scope": "project"}],
                        ensure_ascii=False,
                    ),
                )
            return plugin_management_response(cmd, (("install",), ("uninstall",)))

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        changed = _install_claude_plugins.run().changed

        assert changed is True
        assert any("agent-toolkit@ak110-dotfiles" in c for c in calls if command_matches(c, ["claude", "plugin", "install"]))

    def test_plugins_key_format_is_parsed(self, monkeypatch: pytest.MonkeyPatch):
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)
            if command_matches(cmd, ["claude", "plugin", "list"]):
                return _FakeResult(
                    returncode=0,
                    stdout=json.dumps(
                        {"plugins": [{"name": "agent-toolkit", "version": "0.2.0", "scope": "user"}]},
                        ensure_ascii=False,
                    ),
                )
            if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
                return _FakeResult(
                    returncode=0,
                    stdout=json.dumps([{"name": _claude_common.MARKETPLACE_NAME}], ensure_ascii=False),
                )
            return _FakeResult(returncode=0)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        changed = _install_claude_plugins.run().changed

        assert changed is False
        assert not any(command_matches(c, ["claude", "plugin", "install"]) for c in calls)

    def test_version_missing_treated_as_outdated(self, monkeypatch: pytest.MonkeyPatch):
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)
            if command_matches(cmd, ["claude", "plugin", "list"]):
                return _FakeResult(
                    returncode=0,
                    stdout=json.dumps(
                        [{"id": "agent-toolkit@ak110-dotfiles", "scope": "user"}],
                        ensure_ascii=False,
                    ),
                )
            return plugin_management_response(cmd, (("marketplace", "update"), ("update",)))

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        changed = _install_claude_plugins.run().changed
        assert changed is True
        assert any(command_matches(c, ["claude", "plugin", "update"]) for c in calls)

    def test_installed_plugins_are_read_after_marketplace_is_registered(self, monkeypatch: pytest.MonkeyPatch):
        registered = False
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            nonlocal registered
            calls.append(cmd)
            if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
                return _FakeResult(stdout="[]")
            if command_matches(cmd, ["claude", "plugin", "marketplace", "add"]):
                registered = True
                return _FakeResult()
            if command_matches(cmd, ["claude", "plugin", "list"]):
                entries = [{"id": "agent-toolkit@ak110-dotfiles", "version": "0.2.0", "scope": "user"}] if registered else []
                return _FakeResult(stdout=json.dumps(entries))
            return _FakeResult(returncode=1)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        assert _install_claude_plugins.run().changed is False
        assert not any(command_matches(c, ["claude", "plugin", "install"]) for c in calls)

    def test_empty_list_results_in_full_install(self, monkeypatch: pytest.MonkeyPatch):
        calls: list[list[str]] = []
        fake_run = make_fresh_install_fake(calls)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        changed = _install_claude_plugins.run().changed
        assert changed is True
        assert any(command_matches(c, ["claude", "plugin", "install"]) for c in calls)


class TestReadTargetInfo:
    """marketplace.json の読み込みが run() の install 対象選択に反映されること。"""

    def test_reads_actual_marketplace_json(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ):
        marketplace = tmp_path / ".claude-plugin/marketplace.json"
        marketplace.parent.mkdir()
        marketplace.write_text(json.dumps({"plugins": [{"name": "agent-toolkit", "version": "0.2.0"}]}), encoding="utf-8")
        installed = tmp_path / "claude/plugins/installed_plugins.json"
        installed.parent.mkdir(parents=True)
        installed.write_text('{"plugins": {}}', encoding="utf-8")
        settings = tmp_path / "claude/settings.json"
        settings.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(_common, "find_dotfiles_root", lambda: tmp_path)
        monkeypatch.setattr(_claude_common, "INSTALLED_PLUGINS_PATH", installed)
        monkeypatch.setattr(_claude_common, "SETTINGS_JSON_PATH", settings)
        monkeypatch.setattr(_claude_marketplace, "_SETTINGS_JSON_PATH", settings)
        monkeypatch.setattr(_claude_marketplace, "_KNOWN_MARKETPLACES_PATH", installed.with_name("known_marketplaces.json"))
        # ファイル直接読み取りは無効化して CLI フォールバックを通す
        monkeypatch.setattr(_install_claude_plugins, "_read_installed_plugins_from_file", lambda: None)
        monkeypatch.setattr(_claude_marketplace, "_check_marketplace_from_file", lambda: None)  # noqa: SLF001  # 引数注入では到達不能（グローバル状態の差し替え）
        monkeypatch.setattr(_claude_marketplace, "is_directory_type_registered", lambda: False)
        monkeypatch.setattr(_install_claude_plugins, "_verify_target_plugins", lambda _targets, _failed, _disabled: None)
        monkeypatch.setattr(_install_claude_plugins, "_auto_disable_plugins", lambda _raw, _enabled: (0, 0))
        monkeypatch.setattr(_install_claude_plugins, "compute_recommended_commands", lambda _raw, _enabled: [])
        monkeypatch.setattr(_common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name))
        calls: list[list[str]] = []
        fake_run = make_fresh_install_fake(calls)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        changed = _install_claude_plugins.run().changed
        assert changed is True
        install_calls = [c for c in calls if command_matches(c, ["claude", "plugin", "install"])]

        assert any("agent-toolkit@ak110-dotfiles" in c for c in install_calls)
        assert len(install_calls) == 1

    def test_missing_file_skips_without_cli_calls(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        caplog: pytest.LogCaptureFixture,
    ):
        """marketplace.json がない場合は対象 plugin なしでスキップし、claude CLI を一切呼ばない。"""
        monkeypatch.setattr(_install_claude_plugins, "_read_installed_plugins_from_file", lambda: None)
        monkeypatch.setattr(_common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name))
        # dotfiles_root を marketplace.json が存在しない tmp_path に差し替える
        monkeypatch.setattr(_common, "find_dotfiles_root", lambda: tmp_path)
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)
            return _FakeResult(returncode=0)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        changed = _install_claude_plugins.run().changed
        assert changed is False
        assert not calls
        assert any(
            record.levelname == "WARNING" and "marketplace.json の読み込みに失敗" in record.message for record in caplog.records
        )
