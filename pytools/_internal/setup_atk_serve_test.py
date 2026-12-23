"""pytools._internal.setup_atk_serve のテスト。

各分岐 (非 Linux・euryale 以外・uv 不在・dotfilesルート不在・ランチャー配置・共通処理への委譲) を検証する。
"""

import json
import pathlib
import re
import stat
import subprocess
import typing

import pytest
from agent_toolkit._atk import config as toolkit_config
from agent_toolkit._atk.serve import remote_reads

from pytools._internal import common, host_roles, setup_atk_serve, systemd_user_unit


def _run_linux_euryale(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """テスト共通の Linux + 役割linux_server + uv 配置済み環境をセットアップする。"""
    monkeypatch.setattr(host_roles, "is_linux_server", lambda: True)
    monkeypatch.setattr(setup_atk_serve.pathlib.Path, "home", lambda: tmp_path)
    uv = tmp_path / ".local" / "bin" / "uv"
    uv.parent.mkdir(parents=True, exist_ok=True)
    uv.touch()
    plugin_manifest = tmp_path / "agent-toolkit" / ".claude-plugin" / "plugin.json"
    plugin_manifest.parent.mkdir(parents=True)
    plugin_manifest.write_text('{"version": "2.1.0"}', encoding="utf-8")
    monkeypatch.setattr(common, "resolve_executable", lambda _name, **_kwargs: uv)
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(setup_atk_serve.serve_versions, "startup_revision", lambda _repo: None)


class TestRunPlatformGuard:
    @pytest.mark.parametrize(
        ("platform", "hostname"),
        [("win32", "euryale"), ("linux", "other-host")],
    )
    def test_non_target_environment_excludes_serve(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        platform: str,
        hostname: str,
    ) -> None:
        monkeypatch.setattr(common.sys, "platform", platform)
        monkeypatch.setattr(host_roles.socket, "gethostname", lambda: hostname)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: pytest.fail(str(kwargs)))
        assert setup_atk_serve.run().changed
        assert toolkit_config.resolve_mutable_setting("serve_installed") == "false"
        assert not setup_atk_serve.run().changed


class TestRunUvResolution:
    def test_prefers_local_bin_uv_over_path_lookup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        _run_linux_euryale(monkeypatch, tmp_path)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)

        assert setup_atk_serve.run().changed

        launcher = tmp_path / ".local" / "bin" / "atk-serve"
        content = launcher.read_text(encoding="utf-8")
        assert str(tmp_path / ".local" / "bin" / "uv") in content
        assert "/shims/uv" not in content

    def test_falls_back_to_path_lookup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        _run_linux_euryale(monkeypatch, tmp_path)
        (tmp_path / ".local" / "bin" / "uv").unlink()
        monkeypatch.setattr(
            common,
            "resolve_executable",
            lambda _name, **_kwargs: pathlib.Path("/opt/uv/bin/uv"),
        )
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)

        assert setup_atk_serve.run().changed

        launcher = tmp_path / ".local" / "bin" / "atk-serve"
        assert "/opt/uv/bin/uv" in launcher.read_text(encoding="utf-8")

    def test_missing_uv_skips_setup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _run_linux_euryale(monkeypatch, tmp_path)
        (tmp_path / ".local" / "bin" / "uv").unlink()
        monkeypatch.setattr(common, "resolve_executable", lambda _name, **_kwargs: None)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: pytest.fail(str(kwargs)))

        with caplog.at_level("INFO", logger=setup_atk_serve.logger.name):
            result = setup_atk_serve.run()

        assert result.changed is False
        assert not (tmp_path / ".local" / "bin" / "atk-serve").exists()
        assert any("uvが見つからない" in record.message for record in caplog.records)
        assert any(record.levelname == "WARNING" and "uvが見つからない" in record.message for record in caplog.records)

    def test_missing_dotfiles_root_skips_setup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _run_linux_euryale(monkeypatch, tmp_path)
        monkeypatch.setattr(common, "find_dotfiles_root", lambda: None)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: pytest.fail(str(kwargs)))

        with caplog.at_level("INFO", logger=setup_atk_serve.logger.name):
            result = setup_atk_serve.run()

        assert result.changed is False
        assert not (tmp_path / ".local" / "bin" / "atk-serve").exists()
        assert any("dotfilesルートが見つからない" in record.message for record in caplog.records)


class TestRunLauncherDeployment:
    @pytest.fixture(name="prepared")
    def _prepared(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
        _run_linux_euryale(monkeypatch, tmp_path)
        return tmp_path

    @pytest.mark.parametrize("initial", [None, "stale launcher\n"])
    def test_writes_executable_launcher_before_unit(
        self,
        prepared: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        initial: str | None,
    ) -> None:
        launcher = prepared / ".local" / "bin" / "atk-serve"
        if initial is not None:
            launcher.write_text(initial, encoding="utf-8")
            launcher.chmod(0o600)
        events: list[str] = []
        expected = setup_atk_serve._LAUNCHER_TEMPLATE.format(
            uv=prepared / ".local" / "bin" / "uv",
            dotfiles=prepared,
        )

        def write(path: pathlib.Path, content: str, *, mode: int, tag: str) -> bool:
            del tag
            events.append("write")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            path.chmod(mode)
            return True

        def setup(**kwargs: typing.Any) -> bool:
            events.append("unit")
            assert kwargs["executable_path"] == launcher
            assert launcher.stat().st_mode & stat.S_IXUSR
            assert kwargs["unit_content"] == setup_atk_serve._UNIT_CONTENT + "# agent-toolkit version: 2.1.0\n"
            assert "KillMode=control-group\n" in kwargs["unit_content"]
            assert "CPUWeight=1000\n" in kwargs["unit_content"].partition("[Service]")[2].partition("[Install]")[0]
            assert kwargs["service_name"] == "atk-serve.service"
            assert kwargs["restart_needed"] is True
            assert kwargs["journal_identifier"] == "atk-serve-setup"
            return True

        monkeypatch.setattr(common, "atomic_write_text", write)
        monkeypatch.setattr(systemd_user_unit, "setup", setup)

        assert setup_atk_serve.run().changed
        assert launcher.read_text(encoding="utf-8") == expected
        assert events == ["write", "unit"]

    def test_identical_launcher_skips_write(
        self,
        prepared: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        launcher = prepared / ".local" / "bin" / "atk-serve"
        launcher.write_text(
            setup_atk_serve._LAUNCHER_TEMPLATE.format(
                uv=prepared / ".local" / "bin" / "uv",
                dotfiles=prepared,
            ),
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        toolkit_config.save_mutable_settings(setup_atk_serve._SERVE_SETTINGS)

        def unexpected_write(*args: object, **kwargs: object) -> None:
            del args, kwargs
            raise AssertionError("一致するランチャーを書き直した")

        monkeypatch.setattr(common, "atomic_write_text", unexpected_write)

        def setup(**kwargs: typing.Any) -> bool:
            assert kwargs["restart_needed"] is False
            return True

        monkeypatch.setattr(systemd_user_unit, "setup", setup)
        assert setup_atk_serve.run().changed

    def test_plugin_version_changes_unit_content(
        self,
        prepared: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        observed: list[str] = []

        def setup(**kwargs: typing.Any) -> bool:
            observed.append(kwargs["unit_content"])
            return True

        monkeypatch.setattr(systemd_user_unit, "setup", setup)
        assert setup_atk_serve.run().changed
        manifest = prepared / "agent-toolkit" / ".claude-plugin" / "plugin.json"
        manifest.write_text('{"version": "2.1.1"}', encoding="utf-8")
        assert setup_atk_serve.run().changed
        assert observed[0] != observed[1]
        assert observed[1].endswith("# agent-toolkit version: 2.1.1\n")

    def test_launcher_invokes_worktree_project_without_plugin_cache(
        self,
        prepared: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)
        assert setup_atk_serve.run().changed

        content = (prepared / ".local" / "bin" / "atk-serve").read_text(encoding="utf-8")
        assert "run --no-cache --no-config --no-project --python 3.15 python" in content
        assert f'"{prepared}/agent-toolkit/scripts/launch.py" agent_toolkit/atk.py serve "$@"' in content
        assert "plugins/cache" not in content
        assert "--script" not in content
        assert "find " not in content
        assert "bin/atk" not in content
        assert "exec uv " not in content


class TestRunServeSettings:
    _USER_KEYS = ("serve_host", "remote_hosts")

    @pytest.fixture(name="prepared")
    def _prepared(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
        _run_linux_euryale(monkeypatch, tmp_path)
        for key in (*setup_atk_serve._SERVE_SETTINGS, *self._USER_KEYS):
            monkeypatch.delenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", raising=False)
        return tmp_path

    def test_keeps_saved_values_and_restarts_only_on_change(
        self,
        prepared: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del prepared
        saved = {
            "serve_host": "0.0.0.0",
            "remote_hosts": '["remote-a", "remote-b"]',
            "serve_port": "28767",
            "session_review_auto_start": "false",
        }
        toolkit_config.save_mutable_settings(saved)
        restarts: list[bool] = []

        def setup(**kwargs: typing.Any) -> bool:
            restarts.append(kwargs["restart_needed"])
            return True

        monkeypatch.setattr(systemd_user_unit, "setup", setup)
        assert setup_atk_serve.run().changed
        assert setup_atk_serve.run().changed

        assert restarts == [True, False]
        for key, value in {**saved, "serve_installed": "true"}.items():
            assert toolkit_config.resolve_mutable_setting(key) == value

    def test_unsaved_host_keeps_defaults_without_writing_user_keys(
        self,
        prepared: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del prepared
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)

        assert setup_atk_serve.run().changed

        path = toolkit_config.process_loop_configuration_path()
        stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        # 既定値と同じ導入状態は保存せず、既定値に従わせる。  # pyfltr: allow-comment
        assert "serve_installed" not in stored
        assert toolkit_config.resolve_mutable_setting("serve_installed") == "true"
        assert not set(self._USER_KEYS) & set(stored)
        assert toolkit_config.resolve_mutable_setting("remote_hosts") == "[]"
        assert toolkit_config.resolve_mutable_setting("serve_host") == "127.0.0.1"

    def test_broken_unified_settings_fail_without_overwriting(
        self,
        prepared: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """統一設定を読めない場合は上書きせず、配置へ進まずに次の操作付きの失敗を返す。"""
        del prepared
        path = toolkit_config.process_loop_configuration_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: pytest.fail(str(kwargs)))

        result = setup_atk_serve.run()

        assert result.failure is not None
        assert "保存できない" in result.failure
        assert result.next_action
        assert path.read_text(encoding="utf-8") == "{broken"


def test_run_propagates_setup_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """常駐確認の失敗を post_apply へ伝播させる。"""
    _run_linux_euryale(monkeypatch, tmp_path)

    def fail(**kwargs: object) -> bool:
        del kwargs
        raise systemd_user_unit.SetupError("not running")

    monkeypatch.setattr(systemd_user_unit, "setup", fail)
    with pytest.raises(systemd_user_unit.SetupError):
        setup_atk_serve.run()


def test_run_returns_failure_with_recovery_when_user_manager_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """ユーザーマネージャー停止は例外ではなく、復旧手順を次の操作とする失敗として返す。"""
    _run_linux_euryale(monkeypatch, tmp_path)

    def fail(**kwargs: object) -> bool:
        del kwargs
        raise systemd_user_unit.UserManagerUnavailableError(
            "ユーザーマネージャーが停止", "sudo systemctl start user@1000.service"
        )

    monkeypatch.setattr(systemd_user_unit, "setup", fail)
    outcome = setup_atk_serve.run()
    assert outcome.failure is not None and "ユーザーマネージャーが停止" in outcome.failure
    assert outcome.next_action == "sudo systemctl start user@1000.service"


class TestLegacyPlansViewerUnit:
    @staticmethod
    def _place_legacy_unit(tmp_path: pathlib.Path) -> pathlib.Path:
        path = tmp_path / ".config" / "systemd" / "user" / "claude-plans-viewer.service"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[Unit]\n", encoding="utf-8")
        return path

    @staticmethod
    def _record_subprocess(
        monkeypatch: pytest.MonkeyPatch,
        returncode: int,
    ) -> list[list[str]]:
        calls: list[list[str]] = []

        def run_subprocess(cmd: list[str], **kwargs: typing.Any) -> typing.Any:
            del kwargs
            calls.append(cmd)
            if cmd[2] == "daemon-reload":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, returncode, "", "")

        monkeypatch.setattr(common, "run_subprocess", run_subprocess)
        return calls

    def test_disables_legacy_unit_before_removing_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        _run_linux_euryale(monkeypatch, tmp_path)
        legacy = self._place_legacy_unit(tmp_path)
        calls = self._record_subprocess(monkeypatch, returncode=0)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)

        assert setup_atk_serve.run().changed is True

        assert calls[0] == ["systemctl", "--user", "disable", "--now", "claude-plans-viewer.service"]
        assert ["systemctl", "--user", "daemon-reload"] in calls
        assert not legacy.exists()

    def test_keeps_legacy_unit_when_disable_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        """停止と無効化に失敗した場合はunitファイルを残して失敗と数え、後続の配置を止めない。"""
        _run_linux_euryale(monkeypatch, tmp_path)
        legacy = self._place_legacy_unit(tmp_path)
        calls = self._record_subprocess(monkeypatch, returncode=1)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)

        outcome = setup_atk_serve.run()

        assert outcome.changed is True
        assert outcome.failure is not None
        assert "claude-plans-viewer.service" in outcome.failure
        assert legacy.exists()
        assert ["systemctl", "--user", "daemon-reload"] not in calls

    def test_keeps_legacy_unit_when_removal_raises_os_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        """削除が入出力エラーで失敗した場合もunitファイルを残して失敗と数え、後続の配置を止めない。"""
        _run_linux_euryale(monkeypatch, tmp_path)
        legacy = self._place_legacy_unit(tmp_path)
        calls = self._record_subprocess(monkeypatch, returncode=0)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)
        original_unlink = pathlib.Path.unlink

        def unlink(self: pathlib.Path, **kwargs: typing.Any) -> None:
            if self == legacy:
                raise PermissionError("unitファイルを削除する権限がない")
            original_unlink(self, **kwargs)

        monkeypatch.setattr(setup_atk_serve.pathlib.Path, "unlink", unlink)

        outcome = setup_atk_serve.run()

        assert outcome.changed is True
        assert outcome.failure is not None
        assert "削除できないため残した" in outcome.failure
        assert legacy.exists()
        assert ["systemctl", "--user", "daemon-reload"] not in calls

    def test_absent_legacy_unit_does_not_invoke_systemctl(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        _run_linux_euryale(monkeypatch, tmp_path)
        calls = self._record_subprocess(monkeypatch, returncode=1)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)

        assert setup_atk_serve.run().changed is True

        assert not calls


def _recording_setup(calls: list[dict[str, typing.Any]]) -> typing.Callable[..., bool]:
    def setup(**kwargs: typing.Any) -> bool:
        calls.append(kwargs)
        return True

    return setup


class TestRunCodeRevision:
    _HEAD = "a" * 40
    _OLD = "b" * 40

    @pytest.fixture(name="prepared")
    def _prepared(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
        _run_linux_euryale(monkeypatch, tmp_path)
        for key in setup_atk_serve._SERVE_SETTINGS:
            monkeypatch.delenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", raising=False)
        launcher = tmp_path / ".local" / "bin" / "atk-serve"
        launcher.write_text(
            setup_atk_serve._LAUNCHER_TEMPLATE.format(uv=tmp_path / ".local" / "bin" / "uv", dotfiles=tmp_path),
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        toolkit_config.save_mutable_settings(setup_atk_serve._SERVE_SETTINGS)
        monkeypatch.setattr(setup_atk_serve.serve_versions, "startup_revision", lambda _repo: self._HEAD)
        monkeypatch.setattr(setup_atk_serve, "_IDENTITY_POLL_SECONDS", 0.0)
        return tmp_path

    def _serve(self, monkeypatch: pytest.MonkeyPatch, answers: list[str | None]) -> list[tuple[str, int]]:
        queried: list[tuple[str, int]] = []

        def serve_running(host: str, port: int) -> str | None:
            queried.append((host, port))
            return answers.pop(0) if len(answers) > 1 else answers[0]

        monkeypatch.setattr(setup_atk_serve.serve_versions, "serve_running", serve_running)
        monkeypatch.setattr(setup_atk_serve.serve_versions, "serves_without_revision", lambda _host, _port: False)
        return queried

    def test_restarts_when_running_code_differs_from_checkout(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        del prepared
        queried = self._serve(monkeypatch, [self._OLD, self._HEAD])
        calls: list[dict[str, typing.Any]] = []
        monkeypatch.setattr(systemd_user_unit, "setup", _recording_setup(calls))

        result = setup_atk_serve.run()

        assert result.changed and result.failure is None
        assert calls[0]["restart_needed"] is True
        assert calls[0]["restart_reason"] == "コード更新"
        assert queried[0] == (
            toolkit_config.resolve_mutable_setting("serve_host"),
            int(toolkit_config.resolve_mutable_setting("serve_port")),
        )

    def test_running_checkout_code_is_not_restarted(self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        del prepared
        self._serve(monkeypatch, [self._HEAD])
        calls: list[dict[str, typing.Any]] = []
        monkeypatch.setattr(systemd_user_unit, "setup", _recording_setup(calls))

        result = setup_atk_serve.run()

        assert result.changed and result.failure is None
        assert calls[0]["restart_needed"] is False

    def test_unreachable_service_leaves_restart_to_unit_state(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        del prepared
        self._serve(monkeypatch, [None, self._HEAD])
        calls: list[dict[str, typing.Any]] = []
        monkeypatch.setattr(systemd_user_unit, "setup", _recording_setup(calls))

        result = setup_atk_serve.run()

        assert result.failure is None
        assert calls[0]["restart_needed"] is False

    def test_restarts_a_service_that_cannot_tell_its_code(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        del prepared
        self._serve(monkeypatch, [None, self._HEAD])
        monkeypatch.setattr(setup_atk_serve.serve_versions, "serves_without_revision", lambda _host, _port: True)
        calls: list[dict[str, typing.Any]] = []
        monkeypatch.setattr(systemd_user_unit, "setup", _recording_setup(calls))

        assert setup_atk_serve.run().failure is None
        assert calls[0]["restart_needed"] is True

    def test_reports_failure_when_restarted_service_keeps_old_code(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        del prepared
        self._serve(monkeypatch, [self._OLD])
        monkeypatch.setattr(setup_atk_serve, "_IDENTITY_WAIT_SECONDS", 0.0)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)

        result = setup_atk_serve.run()

        assert result.failure is not None
        assert self._HEAD in result.failure and self._OLD in result.failure
        assert result.next_action == setup_atk_serve._STALE_NEXT_ACTION

    def test_unknown_checkout_revision_skips_query(self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        del prepared
        monkeypatch.setattr(setup_atk_serve.serve_versions, "startup_revision", lambda _repo: None)
        monkeypatch.setattr(setup_atk_serve.serve_versions, "serve_running", lambda *args: pytest.fail(f"照会した: {args}"))
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)

        assert setup_atk_serve.run().failure is None


def test_remote_read_stop_leaves_room_within_the_unit_stop_timeout() -> None:
    """遠隔取得の回収の待ちを強制終了までの時間の半分以下に収め、他の停止処理の余地を残す。  pyfltr: allow-comment"""
    match = re.search(r"^TimeoutStopSec=(\d+)$", setup_atk_serve._UNIT_CONTENT, re.MULTILINE)
    assert match is not None
    assert int(match.group(1)) >= remote_reads.STOP_SECONDS * 2
