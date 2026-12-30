import pathlib
from types import SimpleNamespace

import pytest

from pytools._internal import claude_plugin_references as references


@pytest.mark.windows
@pytest.mark.parametrize("command", ["cd {} && run", "cd '{}'", 'cd "{}"', "PATH={}:other", "cd {};run", "cd {}&&run"])
def test_command_references_version_at_boundary(tmp_path: pathlib.Path, command: str) -> None:
    version = tmp_path / "1.2.30"
    process = references.ReferencingProcess(123, "sh", False, (command.format(version),), True)
    assert references.direct_references((process,), version) == ["sh"]
    assert not references.direct_references((process,), tmp_path / "1.2.3")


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
