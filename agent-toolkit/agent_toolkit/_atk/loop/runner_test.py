from __future__ import annotations

import pathlib
import signal
import types
from typing import Any, cast

import pytest

from agent_toolkit._atk.loop import runner


def test_startup_wait_and_signal_stop_are_announced(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = object.__new__(runner._Loop)
    loop.directory = tmp_path
    loop.supervisor = cast(Any, types.SimpleNamespace(supervisor_id="sup"))
    loop.waiter = cast(Any, types.SimpleNamespace(close=lambda: None))
    loop.stopping = False
    loop.stop_signal = None
    monkeypatch.setattr(runner.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(runner, "generation", lambda _root: "g1")

    def ensure_service(_supervisor_id: str) -> None:
        # pyfltr: allow-comment -- 管理サービスの確認中にCtrl+Cを受けた状況を再現する。
        assert capsys.readouterr().out == "管理サービスの起動を確かめている\n"
        loop._signal(signal.SIGINT, None)

    monkeypatch.setattr(runner.children, "ensure_service", ensure_service)

    assert loop.run() == (0, False)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("監督を起動した（g1、")
    assert lines[-1] == "SIGINTを受けたため監督を止める"
