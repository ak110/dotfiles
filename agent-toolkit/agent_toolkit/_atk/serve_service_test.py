import argparse
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import types

import pytest

from agent_toolkit._atk import config, config_settings, serve_config
from agent_toolkit._atk import serve_service as service
from agent_toolkit._atk import serve_service_state as service_state
from agent_toolkit._atk import serve_windows_service as windows_service
from agent_toolkit._atk.serve import command
from agent_toolkit._common.next_action import ActionableError

_CONFIG = serve_config.ServeConfig("127.0.0.1", 28766)


@pytest.mark.parametrize("saved", ["false", "true"])
def test_the_former_setting_name_keeps_its_value(monkeypatch: pytest.MonkeyPatch, saved: str) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_SERVE_SERVICE", raising=False)
    path = config_settings.config_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"serve_installed": saved, "serve_port": "28999"}), encoding="utf-8")

    assert config.resolve_mutable_setting("serve_service") == saved

    config.save_mutable_settings({"serve_host": "0.0.0.0"})
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert "serve_installed" not in stored
    assert (stored["serve_service"], stored["serve_port"]) == (saved, "28999")


def test_the_new_name_wins_over_the_former_one() -> None:
    path = config_settings.config_file_path()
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
        service.start(lambda _limit: pytest.fail("待たない"))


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
            with pytest.raises(ActionableError, match="前のバージョンのatk serve"):
                service.start(lambda _limit: None)
        else:
            service.start(lambda _limit: None)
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


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("ActiveState=activating\nSubState=auto-restart", "Cannot assign requested address"),
        ("ActiveState=failed\nSubState=failed", "exit-code"),
        ("ActiveState=active\nSubState=running", None),
    ],
)
def test_linux_start_distinguishes_a_crash_from_slow_startup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], state: str, expected: str | None
) -> None:
    elapsed = 0.0

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[0] == "journalctl":
            assert "_SYSTEMD_INVOCATION_ID=4dcbdd5aaebe43b89b2ddba78bf009fe" in argv
            if state.startswith("ActiveState=failed"):
                raise FileNotFoundError("journalctl")
            output = "OSError: Cannot assign requested address"
        elif argv[2] == "show":
            output = "ActiveState=active\nSubState=running\nResult=success"
            if elapsed >= 0.2 and expected:
                output = f"{state}\nResult=exit-code\nExecMainStatus=1\nInvocationID=4dcbdd5aaebe43b89b2ddba78bf009fe"
        else:
            assert argv[2] == "start"
            output = ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service, "time", types.SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    monkeypatch.setattr(serve_config, "resolve_config", lambda: _CONFIG)
    monkeypatch.setattr(service, "_linux_unit_registered", lambda _action: True)
    monkeypatch.setattr(service, "_answers", lambda _config: expected is None and elapsed >= 179)
    monkeypatch.setattr(service.process_tree, "run_with_timeout", run)
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    code = command.dispatch(parser.parse_args(["start"]), home=pathlib.Path.home())
    output = capsys.readouterr()
    if expected:
        assert code == 1 and elapsed < 5
        assert expected in output.err and "atk serve logs" in output.err
    else:
        assert code == 0 and 179 <= elapsed <= 180


def test_a_start_that_never_answers_tells_how_to_apply_a_changed_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "_READY_SECONDS", 0.0)
    monkeypatch.setattr(service, "_answers", lambda _config: False)
    monkeypatch.setattr(service, "_run", lambda *_args: "")
    with pytest.raises(service.OperationFailedError) as error:
        service._start_linux(_CONFIG)
    assert "`atk serve stop`の後に`atk serve start`" in (error.value.next_action or "")


@pytest.mark.skipif(sys.platform == "win32", reason="systemdの操作はLinuxだけが行う")
def test_linux_stop_lasts_until_the_next_start(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def run(argv: list[str], _failure: str, _next_action: str) -> str:
        assert service_state.stopped_by() is None
        calls.append(argv[2])
        return ""

    monkeypatch.setattr(serve_config, "resolve_config", lambda: _CONFIG)
    monkeypatch.setattr(serve_config, "resident", lambda: True)
    monkeypatch.setattr(service, "_linux_unit_registered", lambda _action: True)
    monkeypatch.setattr(service, "_systemctl_active", lambda: True)
    monkeypatch.setattr(service, "_answers", lambda _config: True)
    monkeypatch.setattr(service, "foreground", lambda _config: None)
    monkeypatch.setattr(service, "_run", run)

    assert service.stop() == service.Stopped(was_running=True, kept_until="PCの起動")
    assert service_state.stopped_by() == "user"
    service.start(lambda _limit: None)
    assert not service_state.is_stopped()
    assert calls == ["stop", "start"]


class TestStop:
    @pytest.fixture(autouse=True)
    def _unit(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        monkeypatch.setattr(serve_config, "linux_unit_path", lambda: tmp_path / "atk-serve.service")

    def _stop(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], setting: str) -> tuple[int, str]:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SERVE_SERVICE", setting)
        parser = argparse.ArgumentParser()
        command.build_parser(parser)
        code = command.dispatch(parser.parse_args(["stop"]), home=pathlib.Path.home())
        output = capsys.readouterr()
        return code, output.out + output.err

    @pytest.mark.parametrize("running", [True, False])
    @pytest.mark.parametrize(("setting", "keeps"), [("false", False), ("auto", False), ("true", True)])
    def test_windows(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        setting: str,
        keeps: bool,
        running: bool,
    ) -> None:
        monkeypatch.setattr(service.sys, "platform", "win32")
        service._task_record().parent.mkdir(parents=True, exist_ok=True)
        service._task_record().write_text("{}", encoding="utf-8")
        asked: list[bool] = []

        def alive(_record: pathlib.Path) -> service_state.Running | None:
            asked.append(service_state.is_stopped())
            return service_state.Running(1, 0.0, service=True) if running and len(asked) < 3 else None

        monkeypatch.setattr(service, "_alive", alive)
        code, shown = self._stop(monkeypatch, capsys, setting)
        assert code == 0 and all(asked)
        assert ("サービスを止めた" if running else "動いていない") in shown
        assert ("ログオンまで" in shown) is keeps
        assert "serve_service true" not in shown
        assert service_state.stopped_by() == ("user" if keeps else None)

    @pytest.mark.parametrize("unit", [True, False])
    @pytest.mark.parametrize("setting", ["false", "true"])
    def test_linux(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        setting: str,
        unit: bool,
    ) -> None:
        monkeypatch.setattr(service.sys, "platform", "linux")
        monkeypatch.setattr(service, "_linux_unit_registered", lambda _action: unit)
        monkeypatch.setattr(service, "_systemctl_active", lambda: True)
        stopped: list[list[str]] = []
        monkeypatch.setattr(service, "_run", lambda argv, *_rest: stopped.append(argv))
        code, shown = self._stop(monkeypatch, capsys, setting)
        keeps = unit and setting == "true"
        assert code == 0 and bool(stopped) is unit
        assert ("サービスを止めた" if unit else "動いていない") in shown
        assert ("PCの起動まで" in shown) is keeps
        assert "serve_service true" not in shown
        assert service_state.stopped_by() == ("user" if keeps else None)


@pytest.mark.parametrize(("action", "guides"), [("start", "`atk serve logs`"), ("stop", "`atk serve stop`を再実行")])
def test_a_failed_operation_is_not_shown_as_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], action: str, guides: str
) -> None:
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(serve_config, "resolve_config", lambda: _CONFIG)
    monkeypatch.setattr(service, "_linux_unit_registered", lambda _action: True)
    monkeypatch.setattr(service, "_systemctl_active", lambda: True)
    monkeypatch.setattr(service, "foreground", lambda _config: None)
    monkeypatch.setattr(service.process_tree, "run_with_timeout", _failed_command)
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    assert command.dispatch(parser.parse_args([action]), home=pathlib.Path.home()) == 1
    output = capsys.readouterr()
    assert "拒否" not in output.err and "接続できない" in output.err
    next_action = output.err.partition("次の操作: ")[2]
    assert guides in next_action
    assert ("serve start" in next_action) is (action == "start")
    assert ("応答を待っている（最大180秒）" in output.out) is (action == "start")


def _failed_command(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, 1, "", "接続できない")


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
