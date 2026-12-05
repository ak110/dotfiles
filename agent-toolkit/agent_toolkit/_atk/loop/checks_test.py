"""背景の定期確認と振り返りの起動の試験。  pyfltr: allow-comment"""

import pathlib
import subprocess
import sys
import time
import types
from collections.abc import Iterator
from typing import Any

import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import checks, observe
from agent_toolkit._common import state_paths


class _Process:
    pid = 4242

    def __init__(self) -> None:
        self.running = True

    def poll(self) -> int | None:
        return None if self.running else 0

    def wait(self) -> int:
        while self.running:
            time.sleep(0.01)
        return 0


@pytest.fixture(name="popen")
def _popen(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> Iterator[list[tuple[list[str], pathlib.Path, _Process]]]:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(checks, "_alert_checks", {})
    spawned: list[tuple[list[str], pathlib.Path, _Process]] = []

    def popen(command, **kwargs):
        spawned.append((list(command), kwargs["cwd"], _Process()))
        return spawned[-1][2]

    monkeypatch.setattr(subprocess, "Popen", popen)
    yield spawned
    for _, _, process in spawned:
        process.running = False


def test_background_check_is_reaped_and_logs_under_the_state_directory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(observe, "atk_command", lambda *_: [sys.executable, "-c", "raise SystemExit(7)"])
    child = checks._spawn([], tmp_path, "check.log")  # pylint: disable=protected-access
    try:
        deadline = time.monotonic() + 5
        while child.returncode is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert child.returncode == 7
        assert (tmp_path / "check.log").is_file()
    finally:
        child.wait(timeout=3)


def test_alert_checks_launch_once_per_worktree_without_overlap(monkeypatch, popen, tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    repos = [
        types.SimpleNamespace(worktree=first, branch="develop"),
        types.SimpleNamespace(worktree=first, branch="master"),
        types.SimpleNamespace(worktree=second, branch=None),
    ]
    monkeypatch.setattr(config_settings, "resolve_configured_repositories", lambda: repos)
    assert checks.launch_alert_checks() == 2
    assert [(command[-4:], cwd) for command, cwd, _ in popen] == [
        (["check-alerts", "--periodic", "--target-repo", str(first)], first),
        (["check-alerts", "--periodic", "--target-repo", str(second)], second),
    ]
    popen[0][2].running = False
    assert checks.launch_alert_checks() == 1
    assert popen[-1][1] == first


def test_alert_checks_survive_configuration_error(monkeypatch, popen):
    def broken():
        raise ValueError("登録先のGit作業ツリーを解決できない")

    monkeypatch.setattr(config_settings, "resolve_configured_repositories", broken)
    assert checks.launch_alert_checks() == 0
    assert not popen


def test_review_batch_launch_failure_is_reported_not_raised(monkeypatch, popen, tmp_path, capsys):
    def refuse(*_args, **_kwargs):
        raise OSError("起動できない")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert not checks.launch_review_batch(tmp_path)
    assert not popen
    assert "振り返りを起動できない" in capsys.readouterr().out


def test_spawned_children_do_not_inherit_the_session_start_input(monkeypatch, popen, tmp_path):
    del popen
    monkeypatch.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", "{}")
    captured: dict[str, Any] = {}
    popen_fake = subprocess.Popen

    def capture(command, **kwargs):
        captured.update(kwargs, command=command)
        return popen_fake(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", capture)
    assert checks.launch_review_batch(tmp_path)
    assert captured["command"][-4:] == ["run-skill", "--args", "batch", "agent-toolkit:review-session"]
    assert "AGENT_TOOLKIT_SESSION_START_INPUT" not in captured["env"]
