import concurrent.futures
import pathlib
import subprocess

import pytest
import quart

from agent_toolkit._atk.serve import ssh_transport


class _Process:
    exit_code: int | None = None

    def poll(self) -> int | None:
        return self.exit_code


def test_transport_reuses_live_peer_and_separates_new_generation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[tuple[list[str], _Process]] = []
    stopped: list[_Process] = []

    def spawn(argv, **_kwargs):
        process = _Process()
        launched.append((argv, process))
        return process

    monkeypatch.setattr(subprocess, "Popen", spawn)
    monkeypatch.setattr(pathlib.Path, "is_socket", lambda _path: True)
    monkeypatch.setattr(ssh_transport, "stop_process_tree", stopped.append)
    transport = ssh_transport._Transport(tmp_path)  # pylint: disable=protected-access
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(lambda _: transport.path("first", 10), range(4)))
    assert len(set(paths)) == len(launched) == 1
    first = paths[0]
    second = transport.path("second", 10)
    assert second != first
    launched[0][1].exit_code = 255
    new = transport.path("first", 10)
    assert new not in (first, second)
    assert launched[0][0][-1] == launched[2][0][-1] == "first"
    assert launched[1][0][-1] == "second"
    assert "ProxyCommand=false" not in launched[2][0]
    assert "ProxyCommand=false" in ssh_transport.client_options(first)
    transport.close()
    assert stopped == [launched[2][1], launched[1][1]]
    assert not pathlib.Path(second).parent.exists()
    with pytest.raises(OSError, match="受付を終了"):
        transport.path("first", 10)


@pytest.mark.asyncio
async def test_unsupported_client_preserves_standalone_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ssh_transport, "_runtime_directory", lambda: None)
    app = quart.Quart(__name__)
    ssh_transport.install(app)

    async with app.app_context():
        assert ssh_transport.control_path("peer", 1) is None
        assert ssh_transport.client_options(None) == ()
    ssh_transport.close(app)
