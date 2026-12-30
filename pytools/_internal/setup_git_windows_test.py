import subprocess
import types

import pytest

from pytools import post_apply
from pytools._internal import common, setup_git_windows, winutils
from pytools._internal._test_helpers import windows_process

_INSTALL = r"C:\Program Files\Git"
_UPGRADE = ["winget", "upgrade", "--id", "Git.Git", "--exact"]
_CURRENT = "名前 ID      バージョン ソース\r\n-----\r\nGit  Git.Git 2.56.1.2   winget\r\n"
_OUTDATED = "名前 ID      バージョン 利用可能 ソース\r\n-----\r\nGit  Git.Git 2.56.1.2 2.57.0 winget\r\n"


class _Host:
    def __init__(self) -> None:
        self.listed = subprocess.CompletedProcess([], 0, _OUTDATED, "")
        self.upgraded = subprocess.CompletedProcess([], 0, "", "")
        self.commands: list[list[str]] = []
        self.processes = [windows_process(r"C:\Windows\explorer.exe"), windows_process(r"C:\Program Files\GitHub CLI\gh.exe")]

    def run(self, command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        return self.listed if command[1] == "list" else self.upgraded

    def upgrades(self) -> list[list[str]]:
        return [command[:5] for command in self.commands if command[1] == "upgrade"]


@pytest.fixture(name="host")
def _host(monkeypatch: pytest.MonkeyPatch) -> _Host:
    host = _Host()
    monkeypatch.setattr(setup_git_windows.shutil, "which", lambda name: name)
    monkeypatch.setattr(common, "run_subprocess", host.run)
    monkeypatch.setattr(winutils, "read_git_install_path", lambda: _INSTALL)
    monkeypatch.setattr(setup_git_windows.psutil, "process_iter", lambda: host.processes)
    monkeypatch.setattr(setup_git_windows.sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    monkeypatch.delenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", raising=False)
    return host


def test_interactive_run_announces_confirmation_before_upgrade(
    host: _Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shown: list[str] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[1] == "upgrade":
            shown.append(capsys.readouterr().out)
        return host.run(command, **kwargs)

    monkeypatch.setattr(common, "run_subprocess", run)
    results, _ = post_apply.run(steps=[("Git", setup_git_windows.run)])

    assert [result.changed for result in results] == [True]
    assert host.upgrades() == [_UPGRADE]
    assert "2.57.0へ更新する。管理者の確認の画面が出たら許可する" in shown[0]


def test_declined_confirmation_warns_and_continues(host: _Host, caplog: pytest.LogCaptureFixture) -> None:
    host.upgraded = subprocess.CompletedProcess([], 0x8A150109, "", "canceled by the user")

    outcome = setup_git_windows.run()

    assert outcome.changed is False
    assert outcome.failure is None
    assert "winget upgrade --id Git.Git --exact" in caplog.text


@pytest.mark.parametrize(
    "listed",
    [
        subprocess.CompletedProcess([], 0, _CURRENT, ""),
        subprocess.CompletedProcess([], -1978335212, "", ""),
    ],
)
def test_nothing_is_shown_without_update(
    host: _Host,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    listed: subprocess.CompletedProcess[str],
) -> None:
    host.listed = listed

    outcome = setup_git_windows.run()

    assert not outcome.changed and not outcome.notices and not caplog.text and not capsys.readouterr().out
    assert not host.upgrades()


@pytest.mark.parametrize("mode", ["pipe", "process-loop"])
def test_unattended_run_only_reports_command(host: _Host, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    if mode == "pipe":
        monkeypatch.setattr(setup_git_windows.sys, "stdin", types.SimpleNamespace(isatty=lambda: False))
    else:
        monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")

    (notice,) = setup_git_windows.run().notices

    assert "2.57.0" in notice.message
    assert notice.command == "winget upgrade --id Git.Git --exact"
    assert not host.upgrades()


@pytest.mark.parametrize(
    ("install", "process"),
    [
        (_INSTALL, windows_process(r"C:\Program Files\Git\usr\bin\bash.exe")),
        (_INSTALL, windows_process("git.exe", denied=["exe"])),
        (_INSTALL, windows_process(r"\\?\C:\Program Files\Git\usr\bin\ssh.exe")),
        (r"\\server\share\Git", windows_process(r"\\?\UNC\Server\Share\Git\cmd\git.exe")),
        (None, windows_process(r"D:\Tools\Git\cmd\GIT.EXE")),
        (None, windows_process(r"C:\Program Files\Git\usr\bin\ssh.exe")),
        (None, windows_process(r"\\?\D:\Tools\Git\mingw64\libexec\git-core\git-remote-https.exe")),
    ],
)
def test_running_git_defers_upgrade(
    host: _Host, monkeypatch: pytest.MonkeyPatch, install: str | None, process: types.SimpleNamespace
) -> None:
    monkeypatch.setattr(winutils, "read_git_install_path", lambda: install)
    host.processes.append(process)

    (notice,) = setup_git_windows.run().notices

    assert "見送" in notice.message
    assert not host.upgrades()


def test_system_ssh_does_not_defer_upgrade(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(winutils, "read_git_install_path", lambda: None)
    host.processes.append(windows_process(r"C:\Windows\System32\OpenSSH\ssh.exe"))
    assert setup_git_windows.run().changed
    assert host.upgrades() == [_UPGRADE]
