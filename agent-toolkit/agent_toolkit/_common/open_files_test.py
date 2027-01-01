import os
import pathlib
import sys

import psutil
import pytest

from agent_toolkit._common import open_files


def test_lists_open_files_and_skips_ended_processes(tmp_path: pathlib.Path) -> None:
    held = tmp_path / "使用中.txt"
    ended = 2**30
    with held.open("w", encoding="utf-8"):
        found = open_files.paths([os.getpid(), ended])
    assert found.keys() == {os.getpid()}
    assert any(os.path.samefile(name, held) for name in found[os.getpid()] if os.path.exists(name))


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windowsだけが別のプロセスで読む")
def test_windows_does_not_read_in_the_calling_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(psutil.Process, "open_files", lambda _self: pytest.fail("呼び出したプロセスで読んだ"))
    assert os.getpid() in open_files.paths([os.getpid()])
