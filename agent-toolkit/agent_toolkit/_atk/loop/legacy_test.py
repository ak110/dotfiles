"""旧統括の会話が残る間は新版の`run`を起動しないことを、印を持つ実プロセスで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import time
import typing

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
            # 会話の子が起動するまで待つ。起点だけを示すことと後始末の取りこぼしを防ぐため。  # pyfltr: allow-comment
            deadline = time.monotonic() + 10
            while not psutil.Process(conversation.pid).children():
                assert time.monotonic() < deadline, "会話の子が起動しない"
                time.sleep(0.05)
            assert runner.run() == 1
            error = capsys.readouterr().err
            assert f"会話 PID {conversation.pid}" in error and "全て終わった" in error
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
            assert other.pid not in [pid for pids in legacy.running() for pid in pids]
        finally:
            other.kill()


@pytest.mark.parametrize("marker", [legacy.CLAIM_ENV, legacy.SESSION_ENV])
def test_a_conversation_marked_before_its_id_is_known_is_a_legacy_orchestrator(marker: str) -> None:
    """Codex・agyの会話は会話IDを後から知るので、起動前に渡す印でも検出する。  pyfltr: allow-comment"""
    env = {**os.environ, marker: "legacy"}
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env) as conversation:
        try:
            assert conversation.pid in _until(lambda: legacy.running()[1], conversation.pid)
        finally:
            conversation.kill()


def test_run_refuses_while_the_legacy_orchestrator_body_is_alive(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """会話が無い間も、子を起動し直す旧統括の本体が残れば起動せず、本体の終了まで確かめさせる。  pyfltr: allow-comment"""
    monkeypatch.setattr(runner.loop_store, "root", lambda: tmp_path / "process-loop")
    monkeypatch.setattr(runner, "_Runner", lambda *_args, **_kwargs: pytest.fail("旧統括が居る間は起動しない"))
    code = "import time; time.sleep(60)"
    with subprocess.Popen([sys.executable, "-c", code, "atk", "wi", "process-loop", "--once"]) as body:
        try:
            _until(lambda: legacy.running()[0], body.pid)
            assert runner.run() == 1
            error = capsys.readouterr().err
            assert f"本体 PID {body.pid}" in error and f"kill {body.pid}" in error and "全て終わった" in error
        finally:
            body.kill()


@pytest.mark.parametrize(
    ("argv", "body"),
    [
        (["atk", "wi", "process-loop"], True),
        (["python", "-m", "agent_toolkit.atk", "wi", "process-loop", "--cli-subscription"], True),
        (["atk", "wi", "process-loop", "run", "--once"], False),
        (["atk", "wi", "process-loop", "--help"], False),
        (["atk", "wi", "process-loop", "abort"], False),
        (["atk", "wi", "list"], False),
    ],
)
def test_the_legacy_body_is_the_process_loop_started_without_a_current_subcommand(argv: list[str], body: bool) -> None:
    assert legacy.is_body(argv) is body


def _until(read: typing.Callable[[], list[int]], pid: int) -> list[int]:
    deadline = time.monotonic() + 10
    while pid not in (found := read()):
        assert time.monotonic() < deadline, "印を持つ子が見つからない"
        time.sleep(0.05)
    return found
