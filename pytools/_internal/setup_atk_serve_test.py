import json
import pathlib
import re
import shlex
import stat
import subprocess
import sys
import typing

import pytest
from agent_toolkit._atk import config as toolkit_config
from agent_toolkit._atk import config_settings
from agent_toolkit._atk import serve_service as service
from agent_toolkit._atk import serve_service_state as service_state
from agent_toolkit._atk.serve import remote_reads
from agent_toolkit._atk.serve_config import ServeConfig
from agent_toolkit._atk.service_versions import ServeIdentity
from agent_toolkit._common import published_distribution
from agent_toolkit._testing import distribution_files

from pytools._internal import common, host_roles, post_apply_outcome, setup_atk_serve, systemd_user_unit

_WATCH_START = systemd_user_unit.watch_start


def _run_linux_euryale(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(setup_atk_serve.plugin_environment, "native_launcher", lambda: None)
    monkeypatch.setattr(host_roles, "is_linux_server", lambda: True)
    monkeypatch.setattr(setup_atk_serve.pathlib.Path, "home", lambda: tmp_path)
    uv = tmp_path / ".local" / "bin" / "uv"
    uv.parent.mkdir(parents=True, exist_ok=True)
    uv.touch()
    distribution_files.write_distribution(tmp_path / "agent-toolkit", "2.1.0")
    monkeypatch.setattr(common, "resolve_executable", lambda _name, **_kwargs: uv)
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(setup_atk_serve, "_serve_address", lambda: ("127.0.0.1", 28766))
    monkeypatch.setattr(
        setup_atk_serve.service_versions,
        "serve_identity",
        lambda *_args: ServeIdentity("a" * 40, published_distribution.serving_generation(tmp_path / "agent-toolkit")),
    )
    monkeypatch.setattr(systemd_user_unit, "watch_start", lambda *_args: lambda: None)
    monkeypatch.setattr(service, "foreground", lambda _config: None)


class TestWantedService:
    @pytest.mark.parametrize(
        ("saved", "server", "wanted"),
        [(None, False, False), (None, True, True), ("false", True, False), ("true", False, True)],
    )
    def test_the_users_choice_wins_over_the_role(
        self, monkeypatch: pytest.MonkeyPatch, saved: str | None, server: bool, wanted: bool
    ) -> None:
        monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_SERVE_SERVICE", raising=False)
        monkeypatch.setattr(host_roles, "is_linux_server", lambda: server)
        if saved is not None:
            toolkit_config.save_mutable_settings({"serve_service": saved})
        assert setup_atk_serve._wanted() is wanted

    @pytest.mark.skipif(sys.platform == "win32", reason="systemdのユニットはLinuxだけが扱う")
    def test_an_unwanted_host_loses_only_the_managed_service(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        _run_linux_euryale(monkeypatch, tmp_path)
        toolkit_config.save_mutable_settings({"serve_service": "false"})
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: pytest.fail(str(kwargs)))
        calls: list[list[str]] = []
        monkeypatch.setattr(
            common, "run_subprocess", lambda cmd, **_kwargs: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        )
        assert not setup_atk_serve.run().changed and not calls
        unit = tmp_path / ".config" / "systemd" / "user" / "atk-serve.service"
        unit.parent.mkdir(parents=True)
        unit.touch()
        service_state.mark_stopped("user")
        assert setup_atk_serve.run().changed
        assert calls[0] == ["systemctl", "--user", "disable", "--now", "atk-serve.service"]
        assert not unit.exists()

        started: list[dict[str, typing.Any]] = []
        monkeypatch.setattr(systemd_user_unit, "setup", _recording_setup(started))
        toolkit_config.save_mutable_settings({"serve_service": "true"})
        assert setup_atk_serve.run().failure is None
        assert started

    @pytest.mark.skipif(sys.platform == "win32", reason="systemdのユニットはLinuxだけが扱う")
    @pytest.mark.parametrize(("by", "starts"), [("user", False), ("update", True)])
    def test_only_a_users_stop_survives_an_update(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        by: typing.Literal["user", "update"],
        starts: bool,
    ) -> None:
        _run_linux_euryale(monkeypatch, tmp_path)
        calls: list[dict[str, typing.Any]] = []
        monkeypatch.setattr(systemd_user_unit, "setup", _recording_setup(calls))
        service_state.mark_stopped(by)
        assert setup_atk_serve.run().failure is None
        assert bool(calls) is starts


class TestWindowsService:
    _CONFIG = ServeConfig("127.0.0.1", 28766)

    @pytest.fixture(name="calls")
    def _calls(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> list[str]:
        calls: list[str] = []

        def restart() -> bool:
            calls.append("restart")
            return True

        distribution_files.write_distribution(tmp_path / "agent-toolkit", "2.1.0")
        monkeypatch.setattr(setup_atk_serve.sys, "platform", "win32")
        monkeypatch.setattr(setup_atk_serve, "_wanted", lambda: True)
        monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
        monkeypatch.setattr(setup_atk_serve.serve_config, "resolve_config", lambda: self._CONFIG)
        monkeypatch.setattr(setup_atk_serve, "_IDENTITY_POLL_SECONDS", 0.0)
        monkeypatch.setattr(service, "register_task", lambda _root: bool(calls.append("register")))
        monkeypatch.setattr(service, "unregister_task", lambda: bool(calls.append("unregister")))
        monkeypatch.setattr(service, "restart_for_update", restart)
        monkeypatch.setattr(service, "foreground", lambda _config: None)
        monkeypatch.setattr(service, "launching", lambda: True)
        monkeypatch.setattr(service, "interactive_session", lambda: True)
        return calls

    def _answer(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, calls: list[str], *, current: bool) -> None:
        generation = published_distribution.serving_generation(tmp_path / "agent-toolkit")
        monkeypatch.setattr(
            setup_atk_serve.service_versions,
            "serve_identity",
            lambda *_a: ServeIdentity("a" * 40, generation if current or "restart" in calls else "old"),
        )

    @pytest.mark.parametrize(("current", "expected"), [(True, ["register"]), (False, ["register", "restart"])])
    def test_restarts_only_for_a_new_version(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, calls: list[str], current: bool, expected: list[str]
    ) -> None:
        self._answer(monkeypatch, tmp_path, calls, current=current)
        assert setup_atk_serve.run().failure is None
        assert calls == expected

    def test_an_interrupted_update_is_resumed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, calls: list[str]
    ) -> None:
        self._answer(monkeypatch, tmp_path, calls, current=True)
        monkeypatch.setattr(service, "launching", lambda: False)
        service_state.mark_stopped("update")
        assert setup_atk_serve.run().failure is None
        assert calls == ["register", "restart"]

    @pytest.mark.parametrize("reason", ["user", "foreground", "logged-off"])
    def test_leaves_what_the_update_must_not_touch(
        self, monkeypatch: pytest.MonkeyPatch, calls: list[str], reason: str
    ) -> None:
        monkeypatch.setattr(service, "launching", lambda: False)
        if reason == "user":
            service_state.mark_stopped("user")
        elif reason == "foreground":
            monkeypatch.setattr(service, "foreground", lambda _config: "端末で起動したatk serveが動いている")
        else:
            monkeypatch.setattr(service, "interactive_session", lambda: False)
        assert setup_atk_serve.run().failure is None
        assert calls == ["register"]

    def test_a_choice_made_while_the_update_compares_versions_is_kept(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, calls: list[str]
    ) -> None:
        self._answer(monkeypatch, tmp_path, calls, current=False)
        monkeypatch.setattr(service, "restart_for_update", lambda: False)
        outcome = setup_atk_serve.run()
        assert outcome.failure is None and not outcome.changed

    def test_unwanted_service_is_removed(self, monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
        monkeypatch.setattr(setup_atk_serve, "_wanted", lambda: False)
        assert setup_atk_serve.run().failure is None
        assert calls == ["unregister"]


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
            uv=shlex.quote(str(prepared / ".local" / "bin" / "uv")),
            dotfiles=shlex.quote(str(prepared)),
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
            assert kwargs["unit_content"] == setup_atk_serve._UNIT_CONTENT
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
                uv=shlex.quote(str(prepared / ".local" / "bin" / "uv")),
                dotfiles=shlex.quote(str(prepared)),
            ),
            encoding="utf-8",
        )
        launcher.chmod(0o755)

        def unexpected_write(*args: object, **kwargs: object) -> None:
            del args, kwargs
            raise AssertionError("一致するランチャーを書き直した")

        monkeypatch.setattr(common, "atomic_write_text", unexpected_write)

        def setup(**kwargs: typing.Any) -> bool:
            assert kwargs["restart_needed"] is False
            return False

        monkeypatch.setattr(systemd_user_unit, "setup", setup)
        assert not setup_atk_serve.run().changed

    def test_launcher_invokes_worktree_project_without_plugin_cache(
        self,
        prepared: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)
        assert setup_atk_serve.run().changed

        content = (prepared / ".local" / "bin" / "atk-serve").read_text(encoding="utf-8")
        assert "run --no-cache --no-config --no-project --python 3.15 python" in content
        assert (
            f'{shlex.quote(str(prepared))}/agent-toolkit/scripts/launch.py --prepare-if-missing agent_toolkit/atk.py serve "$@"'
            in content
        )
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
        for key in ("serve_service", *self._USER_KEYS):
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
            return restarts[-1]

        monkeypatch.setattr(systemd_user_unit, "setup", setup)
        assert setup_atk_serve.run().changed
        assert not setup_atk_serve.run().changed

        assert restarts == [True, False]
        for key, value in saved.items():
            assert toolkit_config.resolve_mutable_setting(key) == value

    def test_unsaved_host_keeps_defaults_without_writing_user_keys(
        self,
        prepared: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del prepared
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)

        assert setup_atk_serve.run().changed

        path = config_settings.config_file_path()
        stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        assert "serve_service" not in stored
        assert not set(self._USER_KEYS) & set(stored)
        assert toolkit_config.resolve_mutable_setting("remote_hosts") == "[]"
        assert toolkit_config.resolve_mutable_setting("serve_host") == "127.0.0.1"

    def test_broken_unified_settings_fail_without_overwriting(
        self,
        prepared: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del prepared
        path = config_settings.config_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: pytest.fail(str(kwargs)))

        result = setup_atk_serve.run()

        assert result.failure is not None
        assert str(path) in result.failure
        assert result.next_action
        assert path.read_text(encoding="utf-8") == "{broken"


def test_run_propagates_setup_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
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
    _run_linux_euryale(monkeypatch, tmp_path)

    def fail(**kwargs: object) -> bool:
        del kwargs
        raise systemd_user_unit.UserManagerUnavailableError(
            "ユーザーマネージャーが停止", "sudo systemctl start user@1000.service"
        )

    monkeypatch.setattr(systemd_user_unit, "setup", fail)
    outcome = setup_atk_serve.run()
    assert outcome.changed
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
        _run_linux_euryale(monkeypatch, tmp_path)
        legacy = self._place_legacy_unit(tmp_path)
        calls = self._record_subprocess(monkeypatch, returncode=0)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: True)
        original_unlink = pathlib.Path.unlink

        def unlink(self: pathlib.Path, **kwargs: typing.Any) -> None:
            if self == legacy:
                raise PermissionError("ユニットファイルを削除する権限がない")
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
        return kwargs["restart_needed"]

    return setup


class TestRunCodeGeneration:
    _ADDRESS = ("127.0.0.1", 28766)

    @pytest.fixture(name="prepared")
    def _prepared(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
        _run_linux_euryale(monkeypatch, tmp_path)
        launcher = tmp_path / ".local" / "bin" / "atk-serve"
        launcher.write_text(
            setup_atk_serve._LAUNCHER_TEMPLATE.format(
                uv=shlex.quote(str(tmp_path / ".local" / "bin" / "uv")), dotfiles=shlex.quote(str(tmp_path))
            ),
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        monkeypatch.setattr(setup_atk_serve, "_IDENTITY_POLL_SECONDS", 0.0)
        for name, module in (("a", "A = 1\n"), ("same", "A = 1\n"), ("changed", "A = 2\n")):
            self._write_release(tmp_path, name, module)
        distribution_files.publish(tmp_path, "a")
        return tmp_path

    @staticmethod
    def _write_release(dotfiles: pathlib.Path, name: str, module: str) -> None:
        root = distribution_files.release(dotfiles, name)
        distribution_files.write_distribution(root, f"2.1.0.{name}")
        support = root / "agent_toolkit" / "_common" / "published_distribution.py"
        support.parent.mkdir()
        for path in (support, *(root / file for file in ("scripts/launch.py", "scripts/atk.cmd", "agent_toolkit/atk.py"))):
            path.write_text("", encoding="utf-8")
        (root / "agent_toolkit" / "module.py").write_text(module, encoding="utf-8")

    @staticmethod
    def _running(root: pathlib.Path) -> ServeIdentity:
        return ServeIdentity("a" * 40, published_distribution.serving_generation(root))

    def _run(
        self, monkeypatch: pytest.MonkeyPatch, answers: list[ServeIdentity | None]
    ) -> tuple[post_apply_outcome.PostApplyOutcome, dict[str, typing.Any]]:
        calls: list[dict[str, typing.Any]] = []

        def serve_identity(host: str, port: int) -> ServeIdentity | None:
            assert (host, port) == self._ADDRESS
            return answers.pop(0) if len(answers) > 1 else answers[0]

        monkeypatch.setattr(setup_atk_serve.service_versions, "serve_identity", serve_identity)
        monkeypatch.setattr(systemd_user_unit, "setup", _recording_setup(calls))
        outcome = setup_atk_serve.run()
        assert len(calls) == 1
        return outcome, calls[0]

    @pytest.mark.parametrize(("published", "restarts"), [("a", False), ("same", False), ("changed", True)])
    def test_restarts_only_when_the_published_content_changes(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch, published: str, restarts: bool
    ) -> None:
        old = self._running(distribution_files.release(prepared, "a"))
        (prepared / "agent-toolkit" / "agent_toolkit" / "module.py").write_text("取り込み\n", encoding="utf-8")
        distribution_files.publish(prepared, published)
        target = self._running(distribution_files.release(prepared, published))

        outcome, setup = self._run(monkeypatch, [old, target])

        assert outcome.changed is restarts and outcome.failure is None
        assert setup["restart_needed"] is restarts
        assert setup["restart_reason"] == ("コード更新" if restarts else "")

    def test_current_service_skips_wait(self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        current = self._running(distribution_files.release(prepared, "a"))
        monkeypatch.setattr(setup_atk_serve.service_versions, "serve_identity", lambda *_args: current)
        monkeypatch.setattr(setup_atk_serve, "_wait_for_generation", lambda *_args, **_kwargs: pytest.fail("待機した"))
        monkeypatch.setattr(common, "run_subprocess", lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, "", ""))
        unit = prepared / ".config/systemd/user/atk-serve.service"
        unit.parent.mkdir(parents=True)
        unit.write_text(setup_atk_serve._UNIT_CONTENT, encoding="utf-8")
        assert setup_atk_serve.run() == post_apply_outcome.PostApplyOutcome()

    def test_a_server_run_from_a_terminal_is_shown_instead_of_failing(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        del prepared
        monkeypatch.setattr(service, "foreground", lambda _config: "端末で起動したatk serveがポート28766で動いている")
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **kwargs: pytest.fail(str(kwargs)))
        with caplog.at_level("INFO"):
            assert setup_atk_serve.run().failure is None
        assert "Ctrl+Cを押して" in caplog.text and "`update-dotfiles`を実行する" in caplog.text

    @pytest.mark.parametrize("running", ["checkout", "older-service"])
    def test_moves_a_service_that_does_not_run_the_published_distribution(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch, running: str
    ) -> None:
        target = self._running(distribution_files.release(prepared, "a"))
        before = self._running(prepared / "agent-toolkit") if running == "checkout" else ServeIdentity("b" * 40)

        outcome, setup = self._run(monkeypatch, [before, target])

        assert outcome.failure is None
        assert setup["restart_needed"] is True

    def test_checkout_is_expected_until_a_distribution_is_published(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (prepared / published_distribution.LOCAL_MARKETPLACE / ".claude-plugin" / "marketplace.json").unlink()

        outcome, setup = self._run(monkeypatch, [self._running(prepared / "agent-toolkit")])

        assert outcome.failure is None
        assert setup["restart_needed"] is False

    def test_unreachable_service_leaves_restart_to_unit_state(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        outcome, setup = self._run(monkeypatch, [None, self._running(distribution_files.release(prepared, "a"))])

        assert outcome.failure is None
        assert setup["restart_needed"] is False

    @pytest.mark.parametrize("recovers", [True, False])
    def test_restarts_once_when_a_silent_service_later_answers_with_old_code(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch, recovers: bool
    ) -> None:
        old = self._running(distribution_files.release(prepared, "a"))
        distribution_files.publish(prepared, "changed")
        target = self._running(distribution_files.release(prepared, "changed"))
        answers = [None, None, old]
        calls: list[dict[str, typing.Any]] = []

        def setup(**kwargs: typing.Any) -> bool:
            calls.append(kwargs)
            if kwargs["restart_needed"]:
                answers[:] = [None, target if recovers else old]
            return kwargs["restart_needed"]

        def serve_identity(_host: str, _port: int) -> ServeIdentity | None:
            return answers.pop(0) if len(answers) > 1 else answers[0]

        monkeypatch.setattr(systemd_user_unit, "setup", setup)
        monkeypatch.setattr(setup_atk_serve.service_versions, "serve_identity", serve_identity)
        if not recovers:
            monkeypatch.setattr(setup_atk_serve, "_IDENTITY_WAIT_SECONDS", 0.05)

        outcome = setup_atk_serve.run()

        assert [(call["restart_needed"], call["restart_reason"]) for call in calls] == [(False, ""), (True, "コード更新")]
        assert outcome.changed and (outcome.failure is None) is recovers

    def test_reports_failure_when_restarted_service_keeps_old_code(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        old = self._running(distribution_files.release(prepared, "a"))
        distribution_files.publish(prepared, "changed")
        monkeypatch.setattr(setup_atk_serve, "_IDENTITY_WAIT_SECONDS", 0.0)

        outcome, _setup = self._run(monkeypatch, [old])

        assert outcome.failure is not None and str(old.generation) in outcome.failure
        assert outcome.next_action == setup_atk_serve._STALE_NEXT_ACTION

    def test_a_start_slower_than_the_wait_is_a_warning(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        old = self._running(distribution_files.release(prepared, "a"))
        distribution_files.publish(prepared, "changed")
        monkeypatch.setattr(setup_atk_serve, "_IDENTITY_WAIT_SECONDS", 0.0)

        with caplog.at_level("INFO"):
            outcome, _setup = self._run(monkeypatch, [old, None])

        assert outcome == post_apply_outcome.PostApplyOutcome(changed=True)
        assert [record.levelname for record in caplog.records if "`atk serve versions`" in record.message] == ["WARNING"]

    @pytest.mark.parametrize(
        "states",
        [
            ["active/0/", "activating/1/", "activating/2/"],
            ["active/0/", "failed/0/"],
            ["active/0/", "activating/2/", "activating/2/12"],
        ],
        ids=["crash-loop", "failed", "next-automatic-restart-was-queued"],
    )
    def test_a_start_that_keeps_failing_is_reported_before_the_deadline(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch, states: list[str]
    ) -> None:
        old = self._running(distribution_files.release(prepared, "a"))
        distribution_files.publish(prepared, "changed")

        def show(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            state, restarts, job = (states.pop(0) if len(states) > 1 else states[0]).split("/")
            return subprocess.CompletedProcess(command, 0, f"ActiveState={state}\nNRestarts={restarts}\nJob={job}\n", "")

        monkeypatch.setattr(systemd_user_unit, "watch_start", _WATCH_START)
        monkeypatch.setattr(common, "run_subprocess", show)

        outcome, _setup = self._run(monkeypatch, [old, None])

        assert outcome.failure is not None and "atk-serve.serviceが起動しません" in outcome.failure
        assert outcome.next_action == setup_atk_serve._STALE_NEXT_ACTION

    def test_one_crash_does_not_fail_a_start_that_then_succeeds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        states = ["active/0", "activating/1", "active/1"]
        monkeypatch.setattr(
            common,
            "run_subprocess",
            lambda command, **_: subprocess.CompletedProcess(
                command, 0, "ActiveState={}\nNRestarts={}\n".format(*states.pop(0).split("/")), ""
            ),
        )
        crash = _WATCH_START("atk-serve.service", "test")
        assert crash() is None and crash() is None

    def test_a_restart_without_a_readable_address_is_a_failure(
        self, prepared: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        del prepared
        monkeypatch.setattr(setup_atk_serve, "_serve_address", lambda: None)
        monkeypatch.setattr(systemd_user_unit, "setup", lambda **_kwargs: True)
        outcome = setup_atk_serve.run()
        assert outcome.failure is not None and "待ち受け先" in outcome.failure and outcome.next_action


def test_remote_read_stop_leaves_room_within_the_unit_stop_timeout() -> None:
    match = re.search(r"^TimeoutStopSec=(\d+)$", setup_atk_serve._UNIT_CONTENT, re.MULTILINE)
    assert match is not None
    assert int(match.group(1)) >= remote_reads.STOP_SECONDS * 2


@pytest.mark.skipif(sys.platform == "win32", reason="Linuxのランチャーを実行する")
def test_shell_metacharacters_are_literal(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    home = tmp_path / "it's $HOME"
    _run_linux_euryale(monkeypatch, home)
    monkeypatch.setattr(systemd_user_unit, "setup", lambda **_kwargs: True)
    uv = home / ".local/bin/uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    uv.chmod(0o755)
    assert setup_atk_serve.run().changed
    result = subprocess.run(["sh", str(uv.with_name("atk-serve")), "two words"], capture_output=True, text=True, check=True)
    assert result.stdout.splitlines()[-5:] == [
        str(home / "agent-toolkit/scripts/launch.py"),
        "--prepare-if-missing",
        "agent_toolkit/atk.py",
        "serve",
        "two words",
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="systemdのユニットはLinuxだけが扱う")
def test_reload_failure_after_removal(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _run_linux_euryale(monkeypatch, tmp_path)
    toolkit_config.save_mutable_settings({"serve_service": "false"})
    unit = tmp_path / ".config/systemd/user/atk-serve.service"
    unit.parent.mkdir(parents=True)
    unit.touch()

    def systemctl(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, int(cmd[2] == "daemon-reload"), "output", "diagnostic")

    monkeypatch.setattr(common, "run_subprocess", systemctl)
    outcome = setup_atk_serve.run()
    assert outcome.changed and not unit.exists()
    assert outcome.failure and "output" in outcome.failure and "diagnostic" in outcome.failure
    assert outcome.next_action and "daemon-reload" in outcome.next_action
