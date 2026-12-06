"""process-loopのサービス化の設定がsystemdとそろう振る舞い。  pyfltr: allow-comment

systemctl・loginctl・監督は偽物で置き換える。
"""

from __future__ import annotations

import pathlib
import subprocess
from collections.abc import Sequence

import pytest

from agent_toolkit._atk import config
from agent_toolkit._atk.loop import service
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main

__all__ = ["_isolate_platformdirs"]

TERMINAL_PID = 4100
SERVICE_PID = 4200


class FakeHost:
    """systemdのユーザーマネージャー・loginctl・ログインシェルと、監督の稼働の偽物。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.enabled = False
        self.active = "inactive"
        self.linger = "no"
        self.linger_allowed = True
        self.atk_found = True
        self.service_starts_supervisor = True
        self.terminal_supervisor = False
        self.disable_fails = False
        self.service_supervisor = False

    def run(self, argv: Sequence[str], timeout: float = 0) -> subprocess.CompletedProcess[str]:
        del timeout
        argv = list(argv)
        self.calls.append(argv)
        if argv[:2] == ["systemctl", "--user"]:
            return self._systemctl(argv[2:])
        if argv[0] == "loginctl" and argv[1] == "show-user":
            return subprocess.CompletedProcess(argv, 0, self.linger + "\n", "")
        if argv[0] == "loginctl" and argv[1] == "enable-linger":
            if self.linger_allowed:
                self.linger = "yes"
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 1, "", "Interactive authentication required.")
        if argv[1:] == ["-lc", "command -v atk"]:
            return subprocess.CompletedProcess(
                argv, 0 if self.atk_found else 1, "/home/u/dotfiles/bin/atk\n" if self.atk_found else "", ""
            )
        raise AssertionError(argv)

    def _systemctl(self, arguments: list[str]) -> subprocess.CompletedProcess[str]:
        command = arguments[0]
        if command == "is-enabled":
            return subprocess.CompletedProcess(arguments, 0 if self.enabled else 1, "", "")
        if command == "is-active":
            return subprocess.CompletedProcess(arguments, 0 if self.active == "active" else 3, self.active + "\n", "")
        if command == "enable":
            self.enabled = True
            if self.service_starts_supervisor and not self.terminal_supervisor:
                self.active = "active"
                self.service_supervisor = True
            else:
                # 監督がロックを取れずに終了コード0で終わった、または起動に失敗した。  # pyfltr: allow-comment
                self.active = "inactive"
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if command == "disable":
            if self.disable_fails:
                return subprocess.CompletedProcess(arguments, 1, "", "Failed to disable unit")
            self.enabled = False
            self.active = "inactive"
            self.service_supervisor = False
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if command == "start":
            self.active = "active"
            self.service_supervisor = True
        if command == "stop":
            self.active = "inactive"
            self.service_supervisor = False
        return subprocess.CompletedProcess(arguments, 0, "", "")

    def supervisor_pid(self) -> int | None:
        if self.terminal_supervisor:
            return TERMINAL_PID
        return SERVICE_PID if self.service_supervisor else None

    def systemctl_commands(self) -> list[str]:
        return [" ".join(call[2:]) for call in self.calls if call[:2] == ["systemctl", "--user"]]


@pytest.fixture(name="host")
def _host(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> FakeHost:
    fake = FakeHost()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setattr(service, "_run", fake.run)
    monkeypatch.setattr(service, "supported", lambda: True)
    monkeypatch.setattr(service, "_supervisor_pid", fake.supervisor_pid)
    monkeypatch.setattr(service, "in_service", lambda pid: pid == SERVICE_PID)
    monkeypatch.setattr(service, "START_SECONDS", 0.5)
    monkeypatch.setattr(service, "_POLL_SECONDS", 0.01)
    return fake


def _saved(tmp_path: pathlib.Path) -> str | None:
    del tmp_path
    return config.saved_setting_value(service.SETTING)


def test_enabling_starts_the_service_and_saves_only_after_the_supervisor_runs_in_it(
    tmp_path: pathlib.Path, host: FakeHost, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 0
    capsys.readouterr()
    unit = service.unit_path().read_text(encoding="utf-8")
    assert "ExecStart=/bin/bash -lc 'exec atk wi process-loop run'" in unit
    assert "Restart=on-failure" in unit and "KillMode=process" in unit and "WantedBy=default.target" in unit
    assert host.linger == "yes"
    commands = host.systemctl_commands()
    assert commands.index("daemon-reload") < commands.index(f"enable --now {service.UNIT}")
    assert host.service_supervisor
    assert _saved(tmp_path) == "true"


def test_saving_true_again_while_the_service_runs_changes_nothing(tmp_path: pathlib.Path, host: FakeHost) -> None:
    service.enable()
    before = list(host.calls)
    restore = service.apply("true")
    restore()
    assert host.calls == before
    assert host.service_supervisor


def test_a_supervisor_started_from_a_terminal_rejects_enabling_without_changes(
    tmp_path: pathlib.Path, host: FakeHost, capsys: pytest.CaptureFixture[str]
) -> None:
    host.terminal_supervisor = True
    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 2
    error = capsys.readouterr().err
    assert f"PID {TERMINAL_PID}" in error and "atk wi process-loop stop" in error
    assert not service.unit_path().exists()
    assert host.systemctl_commands() == []
    assert _saved(tmp_path) != "true"


def test_missing_linger_is_reported_with_sudo_and_nothing_is_started(
    tmp_path: pathlib.Path, host: FakeHost, capsys: pytest.CaptureFixture[str]
) -> None:
    host.linger_allowed = False
    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 2
    assert "sudo loginctl enable-linger" in capsys.readouterr().err
    assert not service.unit_path().exists()
    assert host.systemctl_commands() == []
    assert _saved(tmp_path) != "true"


def test_atk_missing_from_the_login_shell_is_rejected(tmp_path: pathlib.Path, host: FakeHost) -> None:
    host.atk_found = False
    with pytest.raises(ActionableError, match="ログインシェル"):
        service.enable()
    assert not service.unit_path().exists()


def test_a_service_whose_supervisor_never_runs_is_rolled_back(
    tmp_path: pathlib.Path, host: FakeHost, capsys: pytest.CaptureFixture[str]
) -> None:
    host.service_starts_supervisor = False
    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 2
    assert "journalctl --user -u" in capsys.readouterr().err
    assert not host.enabled
    assert f"disable --now {service.UNIT}" in host.systemctl_commands()
    assert not service.unit_path().exists()
    assert _saved(tmp_path) != "true"


def test_a_rollback_that_fails_reports_both_failures_and_how_to_check(tmp_path: pathlib.Path, host: FakeHost) -> None:
    del tmp_path
    host.service_starts_supervisor = False
    host.disable_fails = True
    with pytest.raises(ActionableError) as caught:
        service.enable()
    assert "監督が稼働しなかった" in caught.value.reason and "戻せなかった" in caught.value.reason
    assert f"systemctl --user status {service.UNIT}" in caught.value.next_action


def test_a_failed_save_keeps_an_enabled_but_stopped_service_stopped(
    tmp_path: pathlib.Path, host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`atk wi process-loop stop`で止めたまま有効なサービスは、保存の失敗で戻した後も止まったまま。  pyfltr: allow-comment"""
    del tmp_path
    service.enable()
    host.active, host.service_supervisor = "inactive", False

    def fail(updates: dict[str, str]) -> bool:
        raise OSError("書けない")

    monkeypatch.setattr(config, "_save_mutable_settings", fail)
    with pytest.raises(OSError, match="書けない"):
        config.save_mutable_settings({service.SETTING: "true"})
    assert host.enabled and host.active == "inactive"
    assert service.unit_path().read_text(encoding="utf-8") == service.UNIT_CONTENT


def test_a_failed_disable_restores_the_running_service(tmp_path: pathlib.Path, host: FakeHost) -> None:
    del tmp_path
    service.enable()
    host.disable_fails = True
    with pytest.raises(ActionableError, match="止め"):
        service.disable()
    assert host.enabled and host.active == "active"
    assert service.unit_path().exists()


def test_a_failed_save_rolls_the_service_back(tmp_path: pathlib.Path, host: FakeHost, monkeypatch: pytest.MonkeyPatch) -> None:
    del tmp_path

    def fail(updates: dict[str, str]) -> bool:
        raise OSError("書けない")

    monkeypatch.setattr(config, "_save_mutable_settings", fail)
    with pytest.raises(OSError, match="書けない"):
        config.save_mutable_settings({service.SETTING: "true"})
    assert not host.enabled and not host.service_supervisor
    assert not service.unit_path().exists()


def test_disabling_stops_the_service_and_removes_the_unit(
    tmp_path: pathlib.Path, host: FakeHost, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 0
    assert _main(tmp_path, "config", "set", service.SETTING, "false") == 0
    capsys.readouterr()
    assert not host.enabled and not host.service_supervisor
    assert not service.unit_path().exists()
    assert _saved(tmp_path) == "false"


def test_disabling_without_a_unit_leaves_a_terminal_supervisor_alone(tmp_path: pathlib.Path, host: FakeHost) -> None:
    del tmp_path
    host.terminal_supervisor = True
    service.apply("false")()
    assert host.systemctl_commands() == []


def test_unsupported_hosts_reject_enabling_and_accept_disabling(
    tmp_path: pathlib.Path, host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    del tmp_path
    monkeypatch.setattr(service, "supported", lambda: False)
    with pytest.raises(ActionableError, match="Linux"):
        service.apply("true")
    service.apply("false")()
    assert host.calls == []


def test_status_line_tells_whether_the_service_is_set_up(tmp_path: pathlib.Path, host: FakeHost) -> None:
    del tmp_path
    assert "未設定" in (service.status_line() or "")
    service.enable()
    assert service.status_line() == f"サービス: {service.UNIT}（有効、active）"


def test_in_service_reads_the_cgroup_of_the_process(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del tmp_path
    assert not service.in_service(1 << 30)
