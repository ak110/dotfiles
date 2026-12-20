import pathlib
from types import SimpleNamespace

import pytest

from pytools._internal import desktop_commander_runtime as runtime


def test_prepare_retains_running_version_until_exit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    base = tmp_path / "python"
    monkeypatch.setattr(runtime.sys, "base_prefix", str(base))
    (base / "Lib").mkdir(parents=True)
    (base / "Lib/os.py").touch()
    (base / "pythonw.exe").touch()
    node = tmp_path / "node.exe"
    node.touch()
    gateway = tmp_path / "v1/node_modules/gateway/main.js"
    commander = tmp_path / "v1/node_modules/commander/main.js"
    for entry in (gateway, commander):
        entry.parent.mkdir(parents=True)
        entry.write_text("old", encoding="utf-8")
    monkeypatch.setattr(runtime, "_verify", lambda *_: None)
    first = runtime.prepare(node, gateway, commander)
    assert runtime.prepare(node, gateway, commander) == first
    assert all(path.is_file() for path in first)
    new = tmp_path / "v2/node_modules/gateway/main.js"
    new.parent.mkdir(parents=True)
    new.write_text("new", encoding="utf-8")
    second = runtime.prepare(node, new, commander)
    processes = [SimpleNamespace(info={"exe": str(first[0])})]
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda _attrs: processes)
    runtime.collect(second[0])
    assert first[2].read_text(encoding="utf-8") == "old"
    assert second[2].read_text(encoding="utf-8") == "new"
    with monkeypatch.context() as guard:

        def reject(*_args: object) -> None:
            raise OSError("broken")

        guard.setattr(runtime, "_verify", reject)
        with pytest.raises(OSError, match="broken"):
            runtime.prepare(node, new, commander)
        with pytest.raises(OSError, match="broken"):
            runtime.prepare(node, new, new)
        assert all(path.is_file() for path in first)
    processes.clear()
    runtime.collect(second[0])
    assert not first[0].parent.exists()
    assert all(path.is_file() for path in second)
    with pytest.raises(OSError):
        runtime.prepare(tmp_path / "missing.exe", new, commander)
    assert all(path.is_file() for path in second)
    runtime.collect(None)
    assert not second[0].parent.exists()


def test_verify_rejects_non_executable_python(tmp_path: pathlib.Path) -> None:
    (tmp_path / "pythonw.exe").touch()
    with pytest.raises(OSError):
        runtime._verify(tmp_path, ())
