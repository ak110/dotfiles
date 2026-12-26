import pathlib
from types import SimpleNamespace

import pytest

from pytools._internal import claude_plugin_references as references


@pytest.mark.windows
def test_windows_reference_matches_executable_and_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(references.sys, "platform", "win32")
    monkeypatch.setattr(references, "os", SimpleNamespace(name="nt"))
    info = {"username": "user", "name": "Claude.EXE", "cmdline": ["--dir=C:/Plugins/Active/bin"]}
    process = SimpleNamespace(pid=123, username=lambda: "user", as_dict=lambda *_args, **_kwargs: info)
    monkeypatch.setattr(references.psutil, "process_iter", lambda: [process])
    monkeypatch.setattr(references.psutil, "Process", lambda *_args: process)
    processes = references.scan()
    assert processes[0].claude
    assert references.direct_references(processes, pathlib.Path(r"c:\plugins\active")) == ["Claude (pid 123)"]
    assert not references.direct_references(processes, pathlib.Path(r"c:\plugins\act"))
