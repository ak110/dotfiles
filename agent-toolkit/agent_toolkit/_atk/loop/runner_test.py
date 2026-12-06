from __future__ import annotations

import pathlib
import signal
import threading
import types
from typing import Any, cast

import pytest

from agent_toolkit._atk.loop import runner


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
