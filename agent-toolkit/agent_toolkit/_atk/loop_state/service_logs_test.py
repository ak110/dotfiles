from __future__ import annotations

import subprocess
from collections.abc import Sequence
from configparser import ConfigParser
from pathlib import Path

import pytest

from agent_toolkit._atk.loop_state import service
from agent_toolkit._testing.config_support import _main


@pytest.mark.parametrize(
    ("log_options", "journal_options"),
    [
        pytest.param((), ["-n", "80"], id="default"),
        pytest.param(("--since", "today", "--priority", "err"), ["--since", "today", "--priority", "err"], id="filtered"),
        pytest.param(("--since", "2026-12-19T09:00:00+09:00"), ["--since", "@1797638400.000000"], id="audit"),
    ],
)
@pytest.mark.parametrize(
    ("state", "status_rc", "log_rc", "part", "diagnostic", "expected"),
    [
        ("active", 0, 0, "active", "", 0),
        ("inactive", 0, 0, "inactive", "", 0),
        ("failed", 0, 0, "failed", "", 0),
        ("activating", 0, 0, "activating", "", 0),
        ("not-found", 0, 0, "見つからない", "", 0),
        ("not-found", 1, 1, "見つからない", "Permission denied", 1),
        ("", 1, 0, "長い例外", "Failed to connect to bus", 1),
        ("active", 0, 1, "active", "Permission denied", 1),
    ],
)
def test_process_loop_logs_preserves_available_status_and_journal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    log_options: tuple[str, ...],
    journal_options: list[str],
    state: str,
    status_rc: int,
    log_rc: int,
    part: str,
    diagnostic: str,
    expected: int,
) -> None:
    log = "長い例外: " + "詳" * 2570
    calls: list[list[str]] = []

    def run(argv: Sequence[str], *, restoring: bool = False) -> subprocess.CompletedProcess[str]:
        assert not restoring
        calls.append(list(argv))
        if argv[0] == "systemctl":
            load = "not-found" if state == "not-found" else "loaded"
            text = f"LoadState={load}\nActiveState={state}\n"
            if state == "failed":
                text += "SubState=failed\nResult=exit-code\n"
            return subprocess.CompletedProcess(
                argv, status_rc, text if load == "not-found" or not status_rc else "", "Failed to connect to bus"
            )
        body = "-- No entries --" if state == "not-found" else log
        return subprocess.CompletedProcess(argv, log_rc, body if not log_rc else "", "Permission denied")

    monkeypatch.setattr(service, "supported", lambda: True)
    monkeypatch.setattr(service, "_run", run)
    assert _main(tmp_path, "wi", "process-loop", "logs", *log_options) == expected
    out, err = capsys.readouterr()
    assert part in out
    if diagnostic:
        assert diagnostic in err
        assert "サービスを設定したホスト" in err
        assert ("読み取り権限" if log_rc else "ユーザーバス") in err
        assert "起動元の端末" not in err
    else:
        assert err == ""
    if state == "not-found" and not log_rc:
        assert "記録なし" in out and "起動元の端末" in out
    elif not log_rc:
        assert log in out
    if state == "failed":
        assert "稼働状態: failed、実行結果: exit-code" in out
    assert calls == [
        ["systemctl", "--user", "show", "--no-pager", "--property=LoadState,ActiveState,SubState,Result", service.UNIT],
        [
            "journalctl",
            "--user",
            "-u",
            service.UNIT,
            "-t",
            "atk-process-loop",
            "-t",
            "bash",
            "-t",
            "systemd",
            *journal_options,
            "--no-pager",
            "--full",
        ],
    ]


def test_process_loop_logs_explains_invalid_since(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def run(argv: Sequence[str], *, restoring: bool = False) -> subprocess.CompletedProcess[str]:
        assert not restoring
        if argv[0] == "systemctl":
            return subprocess.CompletedProcess(argv, 0, "LoadState=loaded\nActiveState=active\n", "")
        assert argv[argv.index("--since") + 1] == "bad"
        return subprocess.CompletedProcess(argv, 1, "", "Failed to parse timestamp: bad")

    monkeypatch.setattr(service, "supported", lambda: True)
    monkeypatch.setattr(service, "_run", run)
    assert _main(tmp_path, "wi", "process-loop", "logs", "--since", "bad") == 1
    err = capsys.readouterr().err
    assert "--since" in err and "書式" in err and "bad" in err
    assert "読み取り権限" not in err


def test_process_loop_unit_identifies_supervisor_output() -> None:
    unit = ConfigParser(interpolation=None)
    unit.read_string(service.UNIT_CONTENT)
    assert unit["Service"]["SyslogIdentifier"] == "atk-process-loop"


def test_process_loop_logs_reports_unsupported_host_without_running_commands(monkeypatch, capsys, tmp_path) -> None:
    monkeypatch.setattr(service, "supported", lambda: False)
    monkeypatch.setattr(service, "_run", lambda *_args: pytest.fail("未対応の環境で外部コマンドを実行した"))
    assert _main(tmp_path, "wi", "process-loop", "logs") == 1
    err = capsys.readouterr().err
    assert "systemd" in err and "起動元の端末" in err
