"""process-loopのサービス化の設定がsystemdとそろう振る舞い。  pyfltr: allow-comment

systemctl・loginctl・スーパーバイザーは偽物で置き換える。
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import time
from collections.abc import Sequence

import pytest

from agent_toolkit._atk import config, config_screen
from agent_toolkit._atk.loop_state import service
from agent_toolkit._common import storage_locations
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main

__all__ = ["_isolate_platformdirs"]

TERMINAL_PID = 4100
SERVICE_PID = 4200


class FakeHost:
    """systemdのユーザーマネージャー・loginctl・ログインシェルと、スーパーバイザーの稼働の偽物。  pyfltr: allow-comment"""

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
        self.user_manager = True
        self.start_state = "inactive"
        self.query_fails = False

    def run(self, argv: Sequence[str], *, restoring: bool = False) -> subprocess.CompletedProcess[str]:
        del restoring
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
        if command == "show-environment":
            return subprocess.CompletedProcess(arguments, 0 if self.user_manager else 1, "", "Failed to connect to bus")
        if command in ("is-enabled", "is-active") and self.query_fails:
            return subprocess.CompletedProcess(arguments, 124, "", "保存の待ち上限を超えた")
        if command == "is-enabled":
            return subprocess.CompletedProcess(
                arguments, 0 if self.enabled else 1, "enabled\n" if self.enabled else "disabled\n", ""
            )
        if command == "is-active":
            return subprocess.CompletedProcess(arguments, 0 if self.active == "active" else 3, self.active + "\n", "")
        if command == "enable":
            self.enabled = True
            if "--now" not in arguments:
                return subprocess.CompletedProcess(arguments, 0, "", "")
            if self.service_starts_supervisor and not self.terminal_supervisor:
                self.active = "active"
                self.service_supervisor = True
            else:
                # スーパーバイザーがロックを取れずに終了コード0で終わった、または起動に失敗した。  # pyfltr: allow-comment
                self.active = self.start_state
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
    monkeypatch.setattr(service, "_run", fake.run)
    monkeypatch.setattr(service, "supported", lambda: True)
    monkeypatch.setattr(service, "_supervisor_pid", fake.supervisor_pid)
    monkeypatch.setattr(service, "in_service", lambda pid: pid == SERVICE_PID)
    monkeypatch.setattr(service, "_state_directory", lambda: tmp_path / "state" / "process-loop" / "supervisor")
    monkeypatch.setattr(service, "_START_SECONDS", 0.5)
    monkeypatch.setattr(service, "_POLL_SECONDS", 0.01)
    return fake


def _apply(value: str) -> service.Restore:
    with service.saving(value) as restore:
        return restore


def _saved(tmp_path: pathlib.Path) -> str | None:
    del tmp_path
    return config_screen.saved_setting_value(service.SETTING)


def test_enabling_starts_the_service_and_saves_only_after_the_supervisor_runs_in_it(
    tmp_path: pathlib.Path, host: FakeHost, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 0
    capsys.readouterr()
    unit = service.unit_path().read_text(encoding="utf-8")
    assert "ExecStart=/bin/bash -lc 'exec atk wi process-loop run'" in unit
    assert "Restart=on-failure" in unit and "KillMode=" not in unit and "WantedBy=default.target" in unit
    assert host.linger == "yes"
    commands = host.systemctl_commands()
    assert commands.index("daemon-reload") < commands.index(f"enable --now {service.UNIT}")
    assert host.service_supervisor
    assert _saved(tmp_path) == "true"


def test_saving_true_again_while_the_service_runs_changes_nothing(tmp_path: pathlib.Path, host: FakeHost) -> None:
    del tmp_path
    service.enable()
    before = len(host.systemctl_commands())
    restore = _apply("true")
    restore()
    assert host.systemctl_commands()[before:] == ["show-environment", f"is-enabled {service.UNIT}"]
    assert host.service_supervisor


@pytest.mark.parametrize(("linger", "enabled"), [("no", True), ("yes", False), ("no", False)])
def test_saving_true_again_restores_what_a_reboot_needs_without_restarting(
    tmp_path: pathlib.Path, host: FakeHost, linger: str, enabled: bool
) -> None:
    """稼働中にlingerかunitの有効化だけが外れていたら、再保存で戻す。  pyfltr: allow-comment

    稼働中のスーパーバイザーは止めない。
    """
    del tmp_path
    service.enable()
    host.linger, host.enabled = linger, enabled
    before = len(host.systemctl_commands())
    _apply("true")
    assert host.linger == "yes" and host.enabled
    commands = host.systemctl_commands()[before:]
    assert not any(command.startswith(("stop", "start", "restart", "disable")) or "--now" in command for command in commands)
    assert host.service_supervisor and host.active == "active"


def test_an_unreachable_user_manager_is_rejected_before_any_change(
    tmp_path: pathlib.Path, host: FakeHost, capsys: pytest.CaptureFixture[str]
) -> None:
    host.user_manager = False
    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 2
    assert "ユーザーのsystemdに接続できない" in capsys.readouterr().err
    assert host.calls == [["systemctl", "--user", "show-environment"]]
    assert not service.unit_path().exists()
    assert _saved(tmp_path) != "true"


def test_a_save_while_another_save_operates_the_service_is_rejected(tmp_path: pathlib.Path, host: FakeHost) -> None:
    """画面・CLI・SSH先の保存が重なると後の保存は待たずに拒否され、先の保存の値とサービスがそろう。  pyfltr: allow-comment"""
    with service.saving("true"):
        with pytest.raises(ActionableError, match="別の保存"):
            config.save_mutable_settings({service.SETTING: "false"})
        assert host.service_supervisor and service.unit_path().exists()
        config._save_mutable_settings({service.SETTING: "true"})  # noqa: SLF001
    assert _saved(tmp_path) == "true"
    config.save_mutable_settings({service.SETTING: "false"})
    assert _saved(tmp_path) == "false" and not service.unit_path().exists() and not host.service_supervisor


def test_a_slow_start_is_rolled_back_within_the_save_limit(
    tmp_path: pathlib.Path, host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """スーパーバイザーの待ちは復元の時間を残して打ち切り、保存全体が上限内で終わる。  pyfltr: allow-comment"""
    del tmp_path
    host.service_starts_supervisor = False
    host.start_state = "activating"
    monkeypatch.setattr(service, "_START_SECONDS", 60.0)
    monkeypatch.setattr(service, "SAVE_SECONDS", 1.0)
    monkeypatch.setattr(service, "_RESTORE_SECONDS", 0.5)
    started = time.monotonic()
    with pytest.raises(ActionableError, match="スーパーバイザーが稼働しなかった"):
        _apply("true")
    assert time.monotonic() - started < 30.0
    assert not host.enabled and not service.unit_path().exists()


def test_commands_past_the_save_limit_are_not_started(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "_deadline", time.monotonic() + service._RESTORE_SECONDS - 1)  # noqa: SLF001
    result = service._run(["false"])  # noqa: SLF001
    assert result.returncode == 124
    assert service._run(["true"], restoring=True).returncode == 0  # noqa: SLF001


def test_a_supervisor_started_from_a_terminal_rejects_enabling_without_changes(
    tmp_path: pathlib.Path, host: FakeHost, capsys: pytest.CaptureFixture[str]
) -> None:
    host.terminal_supervisor = True
    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 2
    error = capsys.readouterr().err
    assert f"PID {TERMINAL_PID}" in error and "atk wi process-loop stop" in error
    assert not service.unit_path().exists()
    assert host.systemctl_commands() == ["show-environment"]
    assert _saved(tmp_path) != "true"


def test_missing_linger_is_reported_with_sudo_and_nothing_is_started(
    tmp_path: pathlib.Path, host: FakeHost, capsys: pytest.CaptureFixture[str]
) -> None:
    host.linger_allowed = False
    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 2
    assert "sudo loginctl enable-linger" in capsys.readouterr().err
    assert not service.unit_path().exists()
    assert host.systemctl_commands() == ["show-environment"]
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
    assert "atk wi process-loop logs" in capsys.readouterr().err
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
    assert "スーパーバイザーが稼働しなかった" in caught.value.reason and "戻せなかった" in caught.value.reason
    assert "atk wi process-loop logs" in caught.value.next_action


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


def test_disabling_the_autostart_keeps_the_running_service_and_can_be_enabled_again(
    tmp_path: pathlib.Path, host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """終了待ちで止まるスーパーバイザーが、自分のサービスの中から呼ぶ。  pyfltr: allow-comment"""
    monkeypatch.delenv(storage_locations.STORAGE_ROOT_ENV, raising=False)
    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 0
    before = len(host.systemctl_commands())
    host.disable_fails = True
    with pytest.raises(ActionableError):
        service.disable_autostart()
    assert _saved(tmp_path) == "true", "無効にできなければ設定値を変えない"

    host.disable_fails = False
    service.disable_autostart()
    assert host.systemctl_commands()[before:] == [f"disable {service.UNIT}"] * 2, "--nowと停止を使わない"
    assert not host.enabled and _saved(tmp_path) == "false"
    assert service.unit_path().exists()

    assert _main(tmp_path, "config", "set", service.SETTING, "true") == 0
    assert host.enabled and host.service_supervisor and _saved(tmp_path) == "true"


def test_disabling_without_a_unit_leaves_a_terminal_supervisor_alone(tmp_path: pathlib.Path, host: FakeHost) -> None:
    del tmp_path
    host.terminal_supervisor = True
    _apply("false")()
    assert host.systemctl_commands() == []


def test_unsupported_hosts_reject_enabling_and_accept_disabling(
    tmp_path: pathlib.Path, host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    del tmp_path
    monkeypatch.setattr(service, "supported", lambda: False)
    with pytest.raises(ActionableError, match="Linux"):
        _apply("true")
    _apply("false")()
    assert host.calls == []


def test_status_line_tells_whether_the_service_is_set_up(tmp_path: pathlib.Path, host: FakeHost) -> None:
    del tmp_path
    assert "未設定" in (service.status_line() or "")
    service.enable()
    assert service.status_line() == f"サービス: {service.UNIT}（有効、active）"


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("value", ["true", "false"])
def test_an_unknown_service_state_is_rejected_before_any_change(
    tmp_path: pathlib.Path, host: FakeHost, active: bool, value: str
) -> None:
    """状態の照会がタイムアウトや通信失敗で答えない時は、無効・停止と見なさず、何も変えずに拒否する。  pyfltr: allow-comment"""
    del tmp_path
    service.enable()
    if not active:
        host.active, host.service_supervisor = "inactive", False
    host.linger = "no"
    host.query_fails = True
    before = len(host.systemctl_commands())
    with pytest.raises(ActionableError, match="状態を確かめられない"):
        _apply(value)
    assert all(command.startswith(("is-", "show-environment")) for command in host.systemctl_commands()[before:])
    assert host.enabled and host.active == ("active" if active else "inactive")
    assert service.unit_path().read_text(encoding="utf-8") == service.UNIT_CONTENT


def test_an_environment_override_does_not_change_the_saved_service_setting(
    tmp_path: pathlib.Path, host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """サービスと連動しない上書きを許さず、保存した値とサービスの状態をそろえる。  pyfltr: allow-comment"""
    del tmp_path
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_PROCESS_LOOP_SERVICE", "false")
    config.save_mutable_settings({service.SETTING: "true"})
    assert config.resolve_mutable_setting(service.SETTING) == "true"
    assert host.service_supervisor


def test_in_service_reads_the_cgroup_of_the_process(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del tmp_path
    assert not service.in_service(1 << 30)


_OLD_UNITS = {
    "killmode": service.UNIT_CONTENT.replace("TimeoutStopSec", "KillMode=process\nTimeoutStopSec"),
    "before-syslog-identifier": service.UNIT_CONTENT.replace("TimeoutStopSec", "KillMode=process\nTimeoutStopSec").replace(
        "SyslogIdentifier=atk-process-loop\n", ""
    ),
}


@pytest.mark.parametrize("old", _OLD_UNITS.values(), ids=_OLD_UNITS)
def test_old_unit_waits_for_every_generation(host: FakeHost, monkeypatch: pytest.MonkeyPatch, old: str) -> None:
    """起動元の`uv run`と待機の子は残ってよく、旧世代が残る間だけ書き換えを待つ。  pyfltr: allow-comment"""
    del host
    service.enable()
    path = service.unit_path()
    path.write_text(old, encoding="utf-8")
    monkeypatch.delenv(service.storage_locations.STORAGE_ROOT_ENV, raising=False)
    monkeypatch.setattr(service, "unit_path", lambda: path)
    launched = {os.getpid(), os.getppid()}
    monkeypatch.setattr(service, "in_service", launched.__contains__)
    monkeypatch.setattr(service.loop_cgroup, "in_service", launched.__contains__)
    waiter, previous_generation = 1 << 29, 1 << 30
    members = {*launched, waiter, previous_generation}
    monkeypatch.setattr(service.loop_cgroup, "members", lambda group: members)
    calls = []

    def systemctl(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args[0])
        return subprocess.CompletedProcess(args, 0, "/app.slice/atk-process-loop.service", "")

    monkeypatch.setattr(service, "_systemctl", systemctl)
    assert not service.migrate({waiter})
    assert path.read_text(encoding="utf-8") == old
    members.remove(previous_generation)
    assert service.migrate({waiter})
    assert path.read_text(encoding="utf-8") == service.UNIT_CONTENT
    assert calls == ["show", "show", "daemon-reload"]


def test_saving_true_while_an_old_unit_runs_leaves_the_rewrite_to_the_supervisor(host: FakeHost) -> None:
    service.enable()
    old = _OLD_UNITS["before-syslog-identifier"]
    service.unit_path().write_text(old, encoding="utf-8")
    host.enabled = False
    _apply("true")
    assert host.enabled and service.unit_path().read_text(encoding="utf-8") == old
