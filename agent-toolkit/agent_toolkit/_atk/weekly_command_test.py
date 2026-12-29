import asyncio
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

from agent_toolkit._atk import claude_usage_refresh, weekly_account, weekly_command, weekly_schedule
from agent_toolkit._atk.serve import cli as serve_cli
from agent_toolkit._common import session_review
from agent_toolkit._common.process_tree import ReclaimError

_linux = pytest.mark.skipif(sys.platform == "win32", reason="systemdのユーザータイマーはLinuxで確かめる")


@pytest.fixture(name="atk_command")
def _atk_command(tmp_path):
    path = tmp_path / "bin" / "atk"
    path.parent.mkdir()
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@_linux
def test_install_registers_periodic_user_timer(monkeypatch, tmp_path, atk_command):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", f"{atk_command.parent}:/usr/bin")
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(weekly_command.subprocess, "run", run)
    assert weekly_command.install(None) == 0
    units = tmp_path / "config" / "systemd" / "user"
    timer = (units / "atk-weekly.timer").read_text(encoding="utf-8")
    service = (units / "atk-weekly.service").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* *:00/15:00" in timer
    assert "Persistent=true" in timer
    assert f'ExecStart="{atk_command}" weekly run' in service
    assert f'Environment="PATH={atk_command.parent}:/usr/bin"' in service
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "atk-weekly.timer"],
    ]
    calls.clear()
    assert weekly_command.uninstall() == 0
    assert not (units / "atk-weekly.timer").exists()
    assert calls[0] == ["systemctl", "--user", "disable", "--now", "atk-weekly.timer"]


@pytest.mark.linux_vm
@_linux
@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="systemd-analyzeが無い環境")
def test_generated_units_are_valid_for_systemd(tmp_path, atk_command):
    if runtime_dir := os.environ.get("XDG_RUNTIME_DIR"):
        runtime_path = pathlib.Path(runtime_dir)
        runtime_path.mkdir(parents=True, exist_ok=True)
        runtime_path.chmod(0o700)
    for name, content in weekly_command.systemd_units(atk_command, "/usr/bin:/bin").items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    calendar = subprocess.run(
        ["systemd-analyze", "calendar", weekly_command.CALENDAR], capture_output=True, text=True, check=True, timeout=30
    )
    assert "00/15:00" in calendar.stdout
    verified = subprocess.run(
        ["systemd-analyze", "--user", "verify", str(tmp_path / "atk-weekly.timer")],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert verified.returncode == 0, verified.stderr


def test_both_schedulers_stop_a_run_after_the_same_limit(atk_command):
    service = weekly_command.systemd_units(atk_command, "/usr/bin:/bin")[f"{weekly_command.UNIT_NAME}.service"]
    assert f"TimeoutStartSec={weekly_command.RUN_LIMIT_HOURS}h\n" in service
    script = weekly_command.windows_register_script(atk_command)
    assert f"-ExecutionTimeLimit (New-TimeSpan -Hours {weekly_command.RUN_LIMIT_HOURS})" in script


def test_install_skips_plugin_cache_and_temporary_atk(monkeypatch, tmp_path):
    cache = tmp_path / "home" / ".claude" / "plugins" / "cache" / "agent-toolkit" / "1.0" / "scripts"
    cache.mkdir(parents=True)
    (cache / "atk").write_text("#!/bin/sh\n", encoding="utf-8")
    (cache / "atk").chmod(0o755)
    monkeypatch.setenv("PATH", str(cache))
    with pytest.raises(ValueError, match="PATH"):
        weekly_command._stable_atk(None)  # noqa: SLF001


def test_windows_registration_uses_periodic_trigger_and_catch_up(atk_command):
    script = weekly_command.windows_register_script(atk_command)
    assert "-RepetitionInterval (New-TimeSpan -Minutes 15)" in script
    assert "-StartWhenAvailable" in script
    assert f"-Execute '{atk_command}' -Argument 'weekly run'" in script


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windowsのタスクの設定の既定と合わせて確かめる")
def test_windows_registration_runs_on_batteries(atk_command):
    register = weekly_command.windows_register_script(atk_command)
    show = "@($settings.DisallowStartIfOnBatteries, $settings.StopIfGoingOnBatteries) -join ','"
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", register.split("Register-ScheduledTask")[0] + show],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert result.stdout.strip() == "False,False"


@pytest.mark.asyncio
async def test_serve_loop_launches_weekly_run_until_stop(monkeypatch):
    stop = asyncio.Event()
    calls = []

    class Launcher:
        def launch(self):
            calls.append(True)
            stop.set()
            return True

    monkeypatch.setattr(weekly_command, "ServeLauncher", Launcher)
    await serve_cli._weekly_loop(stop)  # noqa: SLF001
    assert calls == [True]


@_linux
def test_serve_submits_via_an_independent_user_service(monkeypatch, tmp_path):
    from agent_toolkit._common import session_review  # noqa: PLC0415

    calls = []
    monkeypatch.setattr(session_review, "directory", lambda: tmp_path)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("SYNTHETIC_TOKEN", "never-in-systemd-arguments")

    def submit(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "", "")

    def unexpected_spawn(*_args, **_kwargs):
        pytest.fail("週次の実行がserveの子プロセスとして起動された")

    monkeypatch.setattr(weekly_command, "run_with_timeout", submit)
    monkeypatch.setattr(weekly_command.subprocess, "Popen", unexpected_spawn)

    assert weekly_command.ServeLauncher().launch()
    assert len(calls) == 1
    command, kwargs = calls[0]
    assert command[:2] == ["systemd-run", "--user"]
    assert "--unit=atk-serve-weekly" in command
    assert "--property=Type=exec" in command
    assert "--collect" in command
    assert "--wait" not in command
    assert command[-2:] == ["weekly", "run"]
    assert not any("never-in-systemd-arguments" in arg for arg in command)
    assert 0 < kwargs["timeout"] < 10


@_linux
@pytest.mark.asyncio
async def test_serve_loop_retries_on_next_check_after_launch_failure(monkeypatch, tmp_path):
    from agent_toolkit._common import session_review  # noqa: PLC0415

    stop = asyncio.Event()
    calls = []

    def submit(command, **_kwargs):
        if command[0] == "systemctl":
            return subprocess.CompletedProcess(command, 0, "inactive\n", "")
        calls.append(command)
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 1, "", "synthetic submission failure")
        stop.set()
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(session_review, "directory", lambda: tmp_path)
    monkeypatch.setattr(weekly_command, "SERVE_CHECK_SECONDS", 0)
    monkeypatch.setattr(weekly_command, "run_with_timeout", submit)
    await serve_cli._weekly_loop(stop)  # noqa: SLF001
    assert len(calls) == 2
    assert calls[0] == calls[1]
    assert not (tmp_path / "weekly" / "serve-run.log").exists()


@_linux
@pytest.mark.parametrize("state", ["active", "activating", "inactive", "failed", None])
def test_serve_skips_only_while_the_previous_weekly_run_is_alive(monkeypatch, tmp_path, state):
    from agent_toolkit._common import session_review  # noqa: PLC0415

    def run(command, **_kwargs):
        if command[0] == "systemd-run":
            error = "Failed to start transient service unit: Unit atk-serve-weekly.service was already loaded"
            return subprocess.CompletedProcess(command, 1, "", error)
        assert "atk-serve-weekly.service" in command
        if state is None:
            raise subprocess.TimeoutExpired(command, 3)
        return subprocess.CompletedProcess(command, 0, f"{state}\n", "")

    monkeypatch.setattr(session_review, "directory", lambda: tmp_path)
    monkeypatch.setattr(weekly_command, "run_with_timeout", run)
    launcher = weekly_command.ServeLauncher()
    if state in {"active", "activating"}:
        assert launcher.launch() is False
    else:
        with pytest.raises(OSError, match="already loaded"):
            launcher.launch()


@pytest.mark.asyncio
async def test_serve_loop_continues_after_an_unexpected_exception(monkeypatch, caplog):
    stop = asyncio.Event()
    calls = []

    class Launcher:
        def launch(self):
            calls.append(True)
            if len(calls) == 1:
                raise RuntimeError("子の停止を確かめられない")
            stop.set()

    monkeypatch.setattr(weekly_command, "ServeLauncher", Launcher)
    monkeypatch.setattr(weekly_command, "SERVE_CHECK_SECONDS", 0)
    await serve_cli._weekly_loop(stop)  # noqa: SLF001
    assert len(calls) == 2
    assert [record.levelname for record in caplog.records] == ["ERROR"]


@pytest.mark.parametrize("failure", [ReclaimError(["残った子"], [], context="試験"), subprocess.TimeoutExpired("claude", 30)])
def test_a_child_that_cannot_be_stopped_skips_the_weekly_run_with_a_warning(monkeypatch, capsys, failure):
    def refresh(*_args):
        raise failure

    monkeypatch.setattr(weekly_schedule, "enabled", lambda _work: True)
    monkeypatch.setattr(session_review, "consultation_open", lambda: False)
    monkeypatch.setattr(weekly_account, "subscription_connection", lambda: None)
    monkeypatch.setattr(claude_usage_refresh, "claude_account_matches", refresh)
    monkeypatch.setattr(claude_usage_refresh, "refresh_claude", refresh)
    assert weekly_command.run_due() == 1
    assert "Claudeの週間上限を確認できない" in capsys.readouterr().err
    assert not weekly_account.confirm_current_account()
    assert "Claudeの週間上限を確認できない" in capsys.readouterr().err
    assert session_review.read(weekly_account._skips_path())["count"] == 2


def test_reset_time_is_fetched_again_right_after_a_failure(monkeypatch):
    calls = []

    def refresh(*_args):
        calls.append(len(calls))
        if len(calls) == 1:
            raise OSError("一時的な失敗")

    monkeypatch.setattr(weekly_account, "subscription_connection", lambda: None)
    monkeypatch.setattr(claude_usage_refresh, "refresh_claude", refresh)
    now = 1_000_000.0
    with pytest.raises(OSError, match="一時的な失敗"):
        weekly_command._refresh_reset(now)
    weekly_command._refresh_reset(now + 900)
    assert len(calls) == 2
    weekly_command._refresh_reset(now + 1800)
    assert len(calls) == 2, "成功した後は6時間省く"
    weekly_command._refresh_reset(now + 900 + 6 * 60 * 60)
    assert len(calls) == 3
