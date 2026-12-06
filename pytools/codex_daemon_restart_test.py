import subprocess
import typing

import pytest

from pytools import codex_daemon_restart
from pytools._internal import codex_daemon_clients


def _judge(monkeypatch: pytest.MonkeyPatch, verdict: str) -> None:
    judgement = codex_daemon_clients.Judgement(
        typing.cast(codex_daemon_clients.Verdict, verdict), 100, method="試験", reason="理由"
    )
    monkeypatch.setattr(codex_daemon_clients, "judge", lambda: judgement)


def _restart_result(monkeypatch: pytest.MonkeyPatch, calls: list[list[str]], result: tuple[int, str] | None) -> None:
    monkeypatch.setattr(codex_daemon_restart.shutil, "which", lambda name: f"/bin/{name}")

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str] | None:
        calls.append(args)
        return None if result is None else subprocess.CompletedProcess(args, result[0], result[1], "")

    monkeypatch.setattr(codex_daemon_restart.common, "run_subprocess", run)


@pytest.mark.parametrize(
    ("verdict", "check", "expected", "restarted"),
    [
        ("no-clients", False, 0, True),
        ("no-clients", True, 0, False),
        ("not-running", False, 0, False),
        ("clients", False, 2, False),
        ("executor-only", False, 2, False),
        ("undetermined", False, 2, False),
    ],
)
def test_restarts_only_without_clients(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verdict: str,
    check: bool,
    expected: int,
    restarted: bool,
) -> None:
    calls: list[list[str]] = []
    _judge(monkeypatch, verdict)
    _restart_result(monkeypatch, calls, (0, 'progress\n{"status":"restarted"}\n'))
    assert codex_daemon_restart.main(["--check"] if check else []) == expected
    assert calls == ([["/bin/codex", "app-server", "daemon", "restart"]] if restarted else [])
    assert "判定:" in capsys.readouterr().out


@pytest.mark.parametrize("result", [(1, '{"status":"restarted"}'), (0, '{"status":"started"}'), (0, "not json"), None])
def test_restart_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], result: tuple[int, str] | None
) -> None:
    _judge(monkeypatch, "no-clients")
    _restart_result(monkeypatch, [], result)
    assert codex_daemon_restart.main([]) == 1
    assert "再起動の失敗" in capsys.readouterr().err
