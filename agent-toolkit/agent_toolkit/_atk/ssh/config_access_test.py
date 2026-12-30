import subprocess

import pytest

from agent_toolkit._atk.ssh import config_access
from agent_toolkit._atk.wi.web_input import WebInputError


@pytest.mark.parametrize(
    ("status", "name", "route"),
    [(0, b"Linux\n", "ssh"), (0, b"MSYS_NT-10.0\n", "ssh-unelevated"), (1, b"", "ssh-unelevated")],
)
def test_host_kind_is_probed_again_only_until_it_is_known(
    monkeypatch: pytest.MonkeyPatch, status: int, name: bytes, route: str
) -> None:
    probes = [(255, b""), (-15, b""), (status, name)]
    calls: list[str] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[-1] == "uname -s":
            calls.append("probe")
            returncode, output = probes.pop(0)
            return subprocess.CompletedProcess(command, returncode, output, b"Permission denied")
        calls.append(command[0])
        return subprocess.CompletedProcess(command, 0, b'{"settings":{}}', b"")

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    with pytest.raises(WebInputError):
        config_access.remote_snapshot("host")
    config_access.remote_snapshot("host")
    calls.clear()
    config_access.remote_snapshot("host", read_only=True)
    config_access.remote_snapshot("host")
    config_access.run_remote_atk("host", "atk config snapshot", timeout=5)
    assert calls == ["probe", route, route, route]
