from __future__ import annotations

import contextlib
import re

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server.wait_exit import WaitExit


def test_help_lists_every_exit_code(capsys: pytest.CaptureFixture[str]) -> None:
    with contextlib.suppress(SystemExit):
        atk.main(["agents", "wait", "--help"])
    section = capsys.readouterr().out.split("\n終了コード:\n", maxsplit=1)[1].split("\n\n", maxsplit=1)[0]
    listed = [int(match) for match in re.findall(r"^\s+(\d+)\s", section, flags=re.MULTILINE)]
    assert listed == [code.value for code in WaitExit]
