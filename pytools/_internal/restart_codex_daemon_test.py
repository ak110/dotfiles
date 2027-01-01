import os
import pathlib
import subprocess
import time
import typing

import pytest

from pytools._internal import codex_daemon_clients, restart_codex_daemon

_INSTALLED = 1_000_000.0


@pytest.fixture(name="restarts")
def _restarts(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> list[float]:
    for version, installed_at in (("1.0.0", _INSTALLED - 500), ("1.0.1", _INSTALLED)):
        manifest = tmp_path / "plugins/cache/ak110-dotfiles/agent-toolkit" / version / ".codex-plugin/plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("{}", encoding="utf-8")
        os.utime(manifest, (installed_at, installed_at))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("UPDATE_DOTFILES_STAGE_DEADLINE", raising=False)
    monkeypatch.setattr(restart_codex_daemon.codex_runtime, "find_runtime_launcher", lambda: pathlib.Path("codex"))
    calls: list[float] = []

    def run(args: list[str], *, timeout: float, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args == ["codex", "app-server", "daemon", "restart"]
        calls.append(timeout)
        return subprocess.CompletedProcess(args, 0, '{"status":"restarted"}', "")

    monkeypatch.setattr(restart_codex_daemon.common, "run_subprocess", run)
    return calls


def _daemon(monkeypatch: pytest.MonkeyPatch, verdict: str, *, started_at: float | None = _INSTALLED - 1) -> None:
    judgement = codex_daemon_clients.Judgement(typing.cast(codex_daemon_clients.Verdict, verdict), 100, reason="理由")
    monkeypatch.setattr(codex_daemon_clients, "daemon_started_at", lambda: started_at)
    monkeypatch.setattr(codex_daemon_clients, "judge", lambda: judgement)


def test_daemon_older_than_the_installation_is_restarted(
    monkeypatch: pytest.MonkeyPatch, restarts: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    _daemon(monkeypatch, "no-clients")
    with caplog.at_level("INFO"):
        outcome = restart_codex_daemon.run()
    assert [message for message in caplog.messages if "停止と起動（" in message]
    assert outcome.changed and not outcome.notices
    assert restarts == [120.0]


@pytest.mark.parametrize("started_at", [_INSTALLED + 1, None], ids=["newer", "stopped"])
def test_current_or_stopped_daemon_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, restarts: list[float], started_at: float | None
) -> None:
    _daemon(monkeypatch, "clients", started_at=started_at)
    outcome = restart_codex_daemon.run()
    assert not outcome.changed and not outcome.notices
    assert not restarts


@pytest.mark.parametrize("verdict", ["clients", "executor-only", "working", "undetermined"])
def test_restart_is_postponed_and_retried_by_the_next_update(
    monkeypatch: pytest.MonkeyPatch, restarts: list[float], verdict: str
) -> None:
    _daemon(monkeypatch, verdict)
    outcome = restart_codex_daemon.run()
    assert outcome.failure is None and not outcome.changed
    (notice,) = outcome.notices
    assert not notice.warning
    assert "次の`update-dotfiles`がもう一度" in notice.message
    assert not restarts

    _daemon(monkeypatch, "no-clients")
    assert restart_codex_daemon.run().changed
    assert len(restarts) == 1


def test_restart_is_not_started_without_enough_time(monkeypatch: pytest.MonkeyPatch, restarts: list[float]) -> None:
    _daemon(monkeypatch, "no-clients")
    monkeypatch.setenv("UPDATE_DOTFILES_STAGE_DEADLINE", str(time.time() + 60))
    outcome = restart_codex_daemon.run()
    assert "残り時間" in outcome.notices[0].message
    assert not restarts


def test_restart_failure_is_a_warning_and_not_a_step_failure(monkeypatch: pytest.MonkeyPatch, restarts: list[float]) -> None:
    del restarts
    _daemon(monkeypatch, "no-clients")
    monkeypatch.setattr(restart_codex_daemon.common, "run_subprocess", lambda *_args, **_kwargs: None)
    outcome = restart_codex_daemon.run()
    assert outcome.failure is None and not outcome.changed
    (notice,) = outcome.notices
    assert notice.warning and "再起動の失敗" in notice.message


@pytest.mark.parametrize("deadline", ["", "invalid"])
def test_invalid_deadline_is_ignored(monkeypatch: pytest.MonkeyPatch, restarts: list[float], deadline: str) -> None:
    _daemon(monkeypatch, "no-clients")
    monkeypatch.setenv("UPDATE_DOTFILES_STAGE_DEADLINE", deadline)
    assert restart_codex_daemon.run().changed
    assert restarts == [120.0]
