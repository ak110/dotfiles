from __future__ import annotations

import json
import pathlib
import signal
import subprocess
import threading
import types
from typing import Any, cast

import pytest

from agent_toolkit._atk.loop import runner
from agent_toolkit._common import display_time


def _loop(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> runner._Loop:
    loop = object.__new__(runner._Loop)
    loop.directory = tmp_path
    loop.supervisor = cast(Any, types.SimpleNamespace(supervisor_id="sup"))
    loop.waiter = cast(Any, types.SimpleNamespace(close=lambda: None))
    loop.stopping = False
    loop.stop_signal = None
    monkeypatch.setattr(runner.signal, "signal", lambda *_args: None)
    return loop


def test_long_service_wait_is_announced_until_it_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = _loop(tmp_path, monkeypatch)
    monkeypatch.setattr(runner, "_WAIT_NOTICE_SECONDS", 0.01)
    reminded = threading.Event()
    original_print = print

    def ensure_service(_supervisor_id: str) -> None:
        assert reminded.wait(5)

    def recording_print(*args: object, **kwargs: Any) -> None:
        if args and str(args[0]).startswith("管理サービスの起動を待っている（"):
            reminded.set()
        original_print(*args, **kwargs)

    monkeypatch.setattr(runner.children, "ensure_service", ensure_service)
    monkeypatch.setattr("builtins.print", recording_print)
    monkeypatch.setattr(runner, "generation", lambda _root: loop._signal(signal.SIGTERM, None) or "g1")

    assert loop.run() == (0, False)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "管理サービスの起動を確かめている"
    assert any(line.startswith("管理サービスの起動を待っている（") for line in lines[1:])
    assert lines[-2].startswith("監督を起動した（g1、")
    assert lines[-1] == "SIGTERMを受けたため監督を止める"


def test_ctrl_c_during_service_wait_reports_the_wait_and_returns_130(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = _loop(tmp_path, monkeypatch)

    def ensure_service(_supervisor_id: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(runner.children, "ensure_service", ensure_service)

    assert loop.run() == (130, False)
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1].startswith("管理サービスの起動待ちを中断した（") and lines[-1].endswith("秒経過）")


def test_supervisor_projects_usage_limit_wait_from_show(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    resets_at = "2026-12-07T03:00:00+00:00"
    waiting = {"type": "usage_limit", "limit_type": "five_hour", "resets_at": resets_at}
    replies = iter(
        [
            {"status": "running", "api_error": waiting},
            {"status": "running", "api_error": {**waiting, "elapsed_seconds": 30}},
            {"status": "running", "api_error": {"type": "overload"}},
            {"status": "running", "api_error": {"type": "usage_limit", "limit_type": "seven_day"}},
        ]
    )

    def show(args: list[str], *, session_id: str, timeout: float) -> subprocess.CompletedProcess[str]:
        assert args == ["agents", "show", "orchestrator"]
        assert session_id == "supervisor"
        return subprocess.CompletedProcess(args, 0, json.dumps(next(replies)), "")

    monkeypatch.setattr(runner.children, "atk", show)
    operations = runner.AgentsOperations(tmp_path)
    operations.supervisor_id = "supervisor"
    assert operations.info("orchestrator").status == "running"
    announcement = capsys.readouterr().out
    assert waiting["limit_type"] in announcement and display_time.format_display_iso(resets_at) in announcement
    path = tmp_path / "usage-limit-wait.json"
    recorded = json.loads(path.read_text(encoding="utf-8"))
    assert (recorded["session_id"], recorded["limit_type"], recorded["resets_at"]) == ("orchestrator", "five_hour", resets_at)
    operations.info("orchestrator")
    operations.info("orchestrator")
    assert not capsys.readouterr().out
    assert json.loads(path.read_text(encoding="utf-8")) == recorded
    operations.info("orchestrator")
    assert "不明" in capsys.readouterr().out
    assert json.loads(path.read_text(encoding="utf-8"))["resets_at"] is None
