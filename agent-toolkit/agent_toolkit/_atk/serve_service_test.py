import json
import os
import pathlib
import socket
import sys
import time

import pytest

from agent_toolkit._atk import config, config_settings, serve_config
from agent_toolkit._atk import serve_service as service
from agent_toolkit._atk import serve_service_state as service_state
from agent_toolkit._atk import serve_windows_service as windows_service
from agent_toolkit._common.next_action import ActionableError

_CONFIG = serve_config.ServeConfig("127.0.0.1", 28766)


@pytest.mark.parametrize("saved", ["false", "true"])
def test_the_former_setting_name_keeps_its_value(monkeypatch: pytest.MonkeyPatch, saved: str) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_SERVE_SERVICE", raising=False)
    path = config.process_loop_configuration_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"serve_installed": saved, "serve_port": "28999"}), encoding="utf-8")

    assert config.resolve_mutable_setting("serve_service") == saved

    config.save_mutable_settings({"serve_host": "0.0.0.0"})
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert "serve_installed" not in stored
    assert (stored["serve_service"], stored["serve_port"]) == (saved, "28999")


def test_the_new_name_wins_over_the_former_one() -> None:
    path = config.process_loop_configuration_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"serve_service": "true", "serve_installed": "false"}), encoding="utf-8")
    assert config_settings.load_config()["serve_service"] == "true"


def test_a_second_server_on_the_same_port_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_state, "_LOCK_WAIT_SECONDS", 0.0)
    record = service_state.server_record(28766)
    with service_state.hold(record, started=time.time(), service=True, subject="atk serve", next_action="止める"):
        assert service.running(28766) == service_state.read(record)
        with (
            pytest.raises(ActionableError, match="既に動いている"),
            service_state.hold(record, started=time.time(), service=False, subject="atk serve", next_action="止める"),
        ):
            pass
        assert service.running(28766) is not None
    assert service.running(28766) is None


def test_a_record_left_by_a_killed_server_is_not_running() -> None:
    record = service_state.server_record(28766)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"pid": os.getpid(), "started": 1.0, "service": True}), encoding="utf-8")
    assert service.running(28766) is None


def test_start_leaves_a_server_run_from_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(serve_config, "resolve_config", lambda: _CONFIG)
    monkeypatch.setattr(service, "_require_linux_unit", lambda: None)
    monkeypatch.setattr(service, "_require_enabled", lambda: None)
    monkeypatch.setattr(service, "_start_linux", lambda _config: pytest.fail("起動しない"))
    monkeypatch.setattr(service, "_start_windows", lambda _config: pytest.fail("起動しない"))
    record = service_state.server_record(_CONFIG.port)
    with (
        service_state.hold(record, started=time.time(), service=False, subject="atk serve", next_action="止める"),
        pytest.raises(ActionableError, match="端末で起動した"),
    ):
        service.start()


@pytest.mark.parametrize(
    ("platform", "active", "refused"), [("win32", False, True), ("linux", False, True), ("linux", True, False)]
)
def test_a_former_version_without_a_record_is_found_by_its_port(
    monkeypatch: pytest.MonkeyPatch, platform: str, active: bool, refused: bool
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        config = serve_config.ServeConfig("127.0.0.1", listener.getsockname()[1])
        started: list[serve_config.ServeConfig] = []
        monkeypatch.setattr(service.sys, "platform", platform)
        monkeypatch.setattr(serve_config, "resolve_config", lambda: config)
        monkeypatch.setattr(service, "_require_linux_unit", lambda: None)
        monkeypatch.setattr(service, "_require_enabled", lambda: None)
        monkeypatch.setattr(service, "_systemctl_active", lambda: active)
        monkeypatch.setattr(service, "_start_linux", started.append)
        monkeypatch.setattr(service, "_start_windows", started.append)
        if refused:
            with pytest.raises(ActionableError, match="前の版のatk serve"):
                service.start()
        else:
            service.start()
        assert bool(started) is not refused


@pytest.mark.parametrize("meanwhile", ["stopped", "foreground"])
def test_an_update_checks_the_users_choice_again_before_restarting(monkeypatch: pytest.MonkeyPatch, meanwhile: str) -> None:
    monkeypatch.setattr(serve_config, "resolve_config", lambda: _CONFIG)
    monkeypatch.setattr(service, "foreground", lambda _config: "端末" if meanwhile == "foreground" else None)
    monkeypatch.setattr(service, "_start_windows", lambda _config: pytest.fail("起動しない"))
    if meanwhile == "stopped":
        service_state.mark_stopped("user")
    assert service.restart_for_update() is False
    assert service_state.stopped_by() == ("user" if meanwhile == "stopped" else None)


def test_a_start_that_never_answers_tells_how_to_apply_a_changed_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "_READY_SECONDS", 0.0)
    monkeypatch.setattr(service, "_answers", lambda _config: False)
    monkeypatch.setattr(service, "_run", lambda _argv, _failure: "")
    with pytest.raises(ActionableError) as error:
        service._start_linux(_CONFIG)
    assert "`atk serve stop`の後に`atk serve start`" in (error.value.next_action or "")


@pytest.mark.skipif(sys.platform == "win32", reason="systemdの操作はLinuxだけが行う")
def test_linux_stop_lasts_until_the_next_start(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def run(argv: list[str], _failure: str) -> str:
        assert service_state.stopped_by() is None
        calls.append(argv[2])
        return ""

    monkeypatch.setattr(serve_config, "resolve_config", lambda: _CONFIG)
    monkeypatch.setattr(service, "_require_linux_unit", lambda: None)
    monkeypatch.setattr(service, "_systemctl_active", lambda: True)
    monkeypatch.setattr(service, "_answers", lambda _config: True)
    monkeypatch.setattr(service, "foreground", lambda _config: None)
    monkeypatch.setattr(service, "_run", run)

    assert service.stop()
    assert service_state.stopped_by() == "user"
    service.start()
    assert not service_state.is_stopped()
    assert calls == ["stop", "start"]


class TestWindowsLauncher:
    def test_restarts_after_a_crash_and_ends_when_stopped(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        codes = [1, 1, 1]

        def run_once(_launched: pathlib.Path) -> int:
            code = codes.pop()
            if not codes:
                service_state.mark_stopped("update")
            return code

        monkeypatch.setattr(windows_service, "_RETRY_SECONDS", (0.0,))
        monkeypatch.setattr(windows_service, "_run_once", run_once)
        assert windows_service.run(tmp_path) == 0
        assert not codes

    def test_a_logon_ends_the_users_stop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        service_state.mark_stopped("user")
        seen: list[tuple[bool, bool]] = []

        def run_once(_launched: pathlib.Path) -> int:
            seen.append((service_state.is_stopped(), service.launching()))
            return 0

        monkeypatch.setattr(windows_service, "_run_once", run_once)
        assert windows_service.main([]) == 0
        assert seen == [(False, True)]
        assert not service.launching()


def test_a_stop_placed_while_the_server_starts_is_not_missed(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from agent_toolkit._atk.serve import cli

    monkeypatch.setattr(cli, "_STOP_MARKER_SECONDS", 0.01)
    service_state.mark_stopped("update")
    requested: list[bool] = []
    asyncio.run(cli._wait_for_stop_marker(lambda: requested.append(True)))
    assert requested == [True]
