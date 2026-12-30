import json
import pathlib
import subprocess

import pytest

from pytools import post_apply
from pytools._internal import claude_common as _claude_common
from pytools._internal import claude_marketplace as _claude_marketplace
from pytools._internal import common as _common
from pytools._internal import install_claude_plugins as _install_claude_plugins

from ._test_helpers import _disable_auto_managed_plugins as _disable_auto_managed_plugins
from ._test_helpers import _fake_target_info as _fake_target_info
from ._test_helpers import _fake_which_present as _fake_which_present
from ._test_helpers import (
    _FakeResult,
    _plugin_list_json,
    assert_scope_user_install_calls,
    command_matches,
    make_fresh_install_fake,
    make_installed_two_plugin_fake,
    plugin_management_response,
)
from ._test_helpers import _isolate_plugin_cleanup as _isolate_plugin_cleanup


class TestPrerequisites:
    def test_missing_claude_skips(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(
            _common,
            "resolve_executable",
            lambda name, **_kwargs: None if name == "claude" else pathlib.Path(name),
        )
        assert _install_claude_plugins.run().changed is False

    def test_missing_uv_skips(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
        monkeypatch.setattr(
            _common,
            "resolve_executable",
            lambda name, **_kwargs: None if name == "uv" else pathlib.Path(name),
        )
        assert _install_claude_plugins.run().changed is False
        assert any(record.levelname == "WARNING" and "uv CLI 未検出" in record.message for record in caplog.records)


@pytest.fixture(name="disable_file_reads")
def _disable_file_reads(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"enabledPlugins": {"agent-toolkit@ak110-dotfiles": True, "sample-plugin@ak110-dotfiles": True}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(_claude_marketplace, "_check_marketplace_from_file", lambda: None)  # noqa: SLF001  # 引数注入では到達不能（グローバル状態の差し替え）
    monkeypatch.setattr(_claude_marketplace, "is_directory_type_registered", lambda: False)


@pytest.mark.usefixtures("fake_which_present", "fake_target_info", "disable_file_reads", "disable_auto_managed_plugins")
class TestRunFlow:
    @pytest.mark.parametrize(
        ("before", "after", "expected_exit"),
        [
            (False, False, 0),
            (None, True, 0),
            (True, False, 1),
            (None, False, 1),
            (None, None, 1),
            (False, None, 0),
            (False, True, 0),
        ],
    )
    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
    def test_activation_summary(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        before: bool | None,
        after: bool | None,
        expected_exit: int,
        encoding: str,
    ) -> None:
        plugin_id = "agent-toolkit@ak110-dotfiles"
        settings = _claude_common.settings_json_path()

        def write_settings(value: bool | None) -> None:
            enabled = {"sample-plugin@ak110-dotfiles": True}
            if value is not None:
                enabled[plugin_id] = value
            settings.write_text(json.dumps({"enabledPlugins": enabled}), encoding=encoding)

        write_settings(before)
        install = make_fresh_install_fake([])

        def install_with_settings(cmd: list[str], **kwargs: object) -> _FakeResult:
            if command_matches(cmd, ["claude", "plugin", "disable", plugin_id, "--scope=user"]):
                write_settings(False)
                return _FakeResult()
            result = install(cmd, **kwargs)
            if command_matches(cmd, ["claude", "plugin", "install", plugin_id]):
                write_settings(after)
            return result

        cli = make_installed_two_plugin_fake([]) if before is False and after is False else install_with_settings
        monkeypatch.setattr(_common, "run_subprocess", cli)
        log_path = tmp_path / "update.log"
        monkeypatch.setattr(post_apply, "_UPDATE_LOG_PATH", log_path)
        monkeypatch.setattr(post_apply.sync_report, "REPORT_PATH", tmp_path / "sync-report.json")
        with pytest.raises(SystemExit) as exit_info:
            post_apply.main(runner=lambda: post_apply.run([("Claude Code plugin", _install_claude_plugins.run)]))

        captured = capsys.readouterr()
        assert exit_info.value.code == expected_exit
        summary = f"失敗 {expected_exit} 件"
        assert summary in log_path.read_text(encoding="utf-8")
        if expected_exit:
            assert summary in captured.out
            assert plugin_id in captured.err
            assert "enabledPlugins" in captured.err
        else:
            assert summary not in captured.out
            assert "失敗" not in captured.err
            assert "再実行" not in captured.err + captured.out
            enabled = json.loads(settings.read_text(encoding=encoding))["enabledPlugins"]
            assert enabled[plugin_id] is (before is not False)
            assert enabled["sample-plugin@ak110-dotfiles"] is True

    @pytest.mark.parametrize("disable_exit", [0, 1])
    def test_failed_restore_reports_reason(self, monkeypatch: pytest.MonkeyPatch, disable_exit: int) -> None:
        plugin_id = "agent-toolkit@ak110-dotfiles"
        settings = _claude_common.settings_json_path()
        settings.write_text(json.dumps({"enabledPlugins": {plugin_id: False}}), encoding="utf-8")
        install = make_fresh_install_fake([])

        def cli(cmd: list[str], **kwargs: object) -> _FakeResult:
            if command_matches(cmd, ["claude", "plugin", "install", plugin_id]):
                settings.write_text(json.dumps({"enabledPlugins": {plugin_id: True}}), encoding="utf-8")
            if command_matches(cmd, ["claude", "plugin", "disable", plugin_id]):
                return _FakeResult(returncode=disable_exit, stderr="permission denied" if disable_exit else "")
            return install(cmd, **kwargs)

        monkeypatch.setattr(_common, "run_subprocess", cli)
        outcome = _install_claude_plugins.run()
        assert outcome.failure is not None and plugin_id in outcome.failure
        assert ("permission denied" if disable_exit else "反映されていません") in outcome.failure

    @pytest.mark.parametrize("content", [None, "{}", '{"enabledPlugins": {}}', "{broken"])
    def test_installed_without_activation_setting(self, monkeypatch: pytest.MonkeyPatch, content: str | None) -> None:
        settings = _claude_common.settings_json_path()
        if content is None:
            settings.unlink()
        else:
            settings.write_text(content, encoding="utf-8")
        monkeypatch.setattr(_common, "run_subprocess", make_installed_two_plugin_fake([]))
        outcome = _install_claude_plugins.run()
        if content == "{broken":
            assert outcome.failure is not None
            assert "settings.json" in outcome.failure and "JSON" in outcome.failure
        else:
            assert outcome.failure is None
        assert (settings.read_text(encoding="utf-8") if settings.exists() else None) == content

    def test_already_installed_up_to_date_skips(self, monkeypatch: pytest.MonkeyPatch):
        calls: list[list[str]] = []

        def _extra(cmd: list[str]) -> _FakeResult | None:
            if command_matches(cmd, ["claude", "plugin", "marketplace", "update"]):
                return _FakeResult(returncode=0)
            return None

        fake_run = make_installed_two_plugin_fake(calls, _extra, default_returncode=1, default_stderr="should not be called")

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        assert _install_claude_plugins.run().changed is False
        assert [c for c in calls if command_matches(c, ["claude", "plugin", "update"])] == []
        assert [c for c in calls if command_matches(c, ["claude", "plugin", "install"])] == []

    def test_fresh_install_happy_path(self, monkeypatch: pytest.MonkeyPatch):
        calls: list[list[str]] = []
        fake_run = make_fresh_install_fake(calls)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        assert _install_claude_plugins.run().changed is True
        assert any(command_matches(c, ["claude", "plugin", "marketplace", "add"]) for c in calls)
        assert_scope_user_install_calls(calls)

    def test_empty_target_versions_skips(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(_install_claude_plugins, "_read_target_info", lambda _root: ({}, set()))
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)
            return _FakeResult(returncode=0)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        assert _install_claude_plugins.run().changed is False
        assert not calls

    def test_plugin_list_failure_is_a_step_failure(self, monkeypatch: pytest.MonkeyPatch):
        seen: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            seen.append(cmd)
            if command_matches(cmd, ["claude", "plugin", "list"]):
                return _FakeResult(returncode=1, stderr="boom")
            return _FakeResult(returncode=0, stdout="[]")

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        outcome = _install_claude_plugins.run()
        assert outcome.failure is not None and "一覧を取得できない" in outcome.failure
        plugin_list_index = next(i for i, command in enumerate(seen) if command_matches(command, ["claude", "plugin", "list"]))
        assert not seen[plugin_list_index + 1 :]

    def test_install_failure_is_a_step_failure_after_verification(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            if command_matches(cmd, ["claude", "plugin", "list"]):
                synced: dict[str, object] = {"id": "agent-toolkit@synced", "version": "0.2.0", "scope": "user"}
                return _FakeResult(stdout=_plugin_list_json(synced))
            if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
                return _FakeResult(returncode=0, stdout="[]")
            if command_matches(cmd, ["claude", "plugin", "marketplace", "add"]):
                return _FakeResult(returncode=0)
            if command_matches(cmd, ["claude", "plugin", "install"]):
                return _FakeResult(returncode=1, stderr="install failed")
            return _FakeResult(returncode=1)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        with caplog.at_level("WARNING"):
            outcome = _install_claude_plugins.run()
        assert outcome.failure is not None and "2 件" in outcome.failure
        for name in ("agent-toolkit", "sample-plugin"):
            assert f"claude plugin install {name}@ak110-dotfiles" in caplog.text
            assert name not in outcome.failure
        assert any(record.levelname == "WARNING" and "インストールに失敗" in record.message for record in caplog.records)

    def test_claude_timeout_is_swallowed(self, monkeypatch: pytest.MonkeyPatch):
        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            raise subprocess.TimeoutExpired(cmd, timeout=1)

        monkeypatch.setattr(_common.subprocess, "Popen", fake_run)

        assert _install_claude_plugins.run().changed is False

    def test_project_scope_ignored_in_version_check(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
        calls: list[tuple[list[str], object]] = []
        monkeypatch.setattr(_install_claude_plugins, "_read_target_info", lambda _root: ({"agent-toolkit": "0.2.0"}, set()))

        def fake_run(cmd, **kwargs):  # noqa: ANN001
            calls.append((cmd, kwargs.get("cwd")))
            if command_matches(cmd, ["claude", "plugin", "list"]):
                user: list[dict[str, object]] = [
                    {"id": "agent-toolkit@ak110-dotfiles", "folderVersion": "0.2.0", "scope": "user"}
                ]
                installed = any(command_matches(call, ["claude", "plugin", "install"]) for call, _cwd in calls)
                return _FakeResult(
                    returncode=0,
                    stdout=_plugin_list_json(
                        {
                            "id": "agent-toolkit@ak110-dotfiles",
                            "version": "0.2.0",
                            "scope": "project",
                            "projectPath": str(tmp_path),
                        },
                        *(user if installed else []),
                    ),
                )
            return plugin_management_response(cmd, (("install",), ("uninstall",)))

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        assert _install_claude_plugins.run().changed is True

        install_calls = [cmd for cmd, _cwd in calls if command_matches(cmd, ["claude", "plugin", "install"])]
        assert any("agent-toolkit@ak110-dotfiles" in c for c in install_calls)

        uninstall_calls = [cmd for cmd, _cwd in calls if command_matches(cmd, ["claude", "plugin", "uninstall"])]
        assert not uninstall_calls, f"プロジェクトスコープを除去している: {uninstall_calls}"

    @pytest.mark.parametrize(("status", "via_update"), [(0, False), (1, False), (1, True)])
    def test_deprecated_plugin_uninstalled(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
        via_update: bool,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(
            _install_claude_plugins,
            "_read_target_info",
            lambda _root: ({"agent-toolkit": "0.2.0"}, {"old-plugin"}),
        )
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)
            if command_matches(cmd, ["claude", "plugin", "list"]):
                user: list[dict[str, object]] = [
                    {"id": "agent-toolkit@ak110-dotfiles", "folderVersion": "0.2.0", "scope": "user"}
                ]
                installed = any(command_matches(call, ["claude", "plugin", "install"]) for call in calls)
                return _FakeResult(
                    returncode=0,
                    stdout=_plugin_list_json(
                        {"id": "old-plugin@ak110-dotfiles", "version": "0.5.0", "scope": "user"},
                        *(user if installed else []),
                    ),
                )
            if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
                return _FakeResult(
                    returncode=0,
                    stdout=json.dumps([{"name": _claude_common.MARKETPLACE_NAME}], ensure_ascii=False),
                )
            if command_matches(cmd, ["claude", "plugin", "uninstall"]):
                return _FakeResult(returncode=status, stderr="permission denied" if status else "")
            if command_matches(cmd, ["claude", "plugin", "install"]):
                return _FakeResult(returncode=0)
            return _FakeResult(returncode=1)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        if status:
            if via_update:
                monkeypatch.setenv("UPDATE_DOTFILES_RUN_ID", "test")
            else:
                monkeypatch.delenv("UPDATE_DOTFILES_RUN_ID", raising=False)
            monkeypatch.setattr(post_apply, "_UPDATE_LOG_PATH", tmp_path / "update.log")
            monkeypatch.setattr(post_apply.sync_report, "REPORT_PATH", tmp_path / "sync-report.json")
            step = next(step for step in post_apply.DEFAULT_STEPS if step.run == _install_claude_plugins.run)
            with pytest.raises(SystemExit) as exit_info:
                post_apply.main(runner=lambda: post_apply.run([(step.name, step.run)]))
            captured = capsys.readouterr()
            assert exit_info.value.code == 1 and "失敗 1 件" in captured.out
            assert "削除" in step.name and step.name in captured.err
            assert "permission denied" in captured.err
            assert "claude plugin uninstall old-plugin@ak110-dotfiles --scope=user --keep-data" in captured.err
            assert sum("old-plugin" in line for line in captured.err.splitlines()) == 1
            assert (captured.out + captured.err).replace("`", "").count("update-dotfilesを再実行") == int(not via_update)
        else:
            outcome = _install_claude_plugins.run()
            assert outcome.changed and outcome.failure is None

        uninstall_calls = [c for c in calls if command_matches(c, ["claude", "plugin", "uninstall"])]
        assert any("old-plugin@ak110-dotfiles" in c and "--scope=user" in c and "--keep-data" in c for c in uninstall_calls)

        install_calls = [c for c in calls if command_matches(c, ["claude", "plugin", "install"])]
        assert any("agent-toolkit@ak110-dotfiles" in c for c in install_calls)


@pytest.mark.usefixtures("fake_which_present", "fake_target_info", "disable_file_reads", "disable_auto_managed_plugins")
class TestManagedPluginFailures:
    def test_auto_disable_failure_is_reported_as_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_install_claude_plugins, "_auto_disable_plugins", lambda _raw, _enabled: (0, 1))
        calls: list[list[str]] = []
        monkeypatch.setattr(_common, "run_subprocess", make_installed_two_plugin_fake(calls))

        outcome = _install_claude_plugins.run()
        assert outcome.failure is not None
        assert "自動無効化に失敗" in outcome.failure
