import pathlib

import pytest

from agent_toolkit._common import service_alive


def test_owner_is_not_held_on_windows(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "services" / "agents-server"
    marker = service_alive.marker(directory, "1:2")
    marker.parent.mkdir(parents=True)
    marker.touch()
    monkeypatch.setattr(service_alive.os, "name", "nt")
    monkeypatch.delattr(service_alive, "fcntl", raising=False)
    held = service_alive.owner_held(tmp_path, 1, "linux:2")
    monkeypatch.undo()
    assert held is False
