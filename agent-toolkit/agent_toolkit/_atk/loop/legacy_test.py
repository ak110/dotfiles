"""旧統括の会話が残る間は新版の`run`を起動しないことを、印を持つ実プロセスで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

import psutil
import pytest

from agent_toolkit._atk.loop import legacy, runner


def test_run_refuses_while_a_legacy_orchestrator_conversation_is_alive(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(runner.loop_store, "root", lambda: tmp_path / "process-loop")
    monkeypatch.setattr(runner, "_Runner", lambda *_args, **_kwargs: pytest.fail("旧統括が居る間は起動しない"))
    env = {**os.environ, legacy.SESSION_ENV: "legacy-session"}
    code = (
        "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"
    )
    with subprocess.Popen([sys.executable, "-c", code], env=env) as conversation:
        try:
            assert runner.run() == 1
            error = capsys.readouterr().err
            assert f"PID {conversation.pid}" in error and f"kill {conversation.pid}" in error
            assert not (tmp_path / "process-loop").exists()
        finally:
            for child in psutil.Process(conversation.pid).children(recursive=True):
                child.kill()
            conversation.kill()


def test_update_dotfiles_marker_alone_is_not_a_legacy_orchestrator() -> None:
    env = {**os.environ, "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1"}
    env.pop(legacy.SESSION_ENV, None)
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env) as other:
        try:
            assert other.pid not in legacy.running()
        finally:
            other.kill()
