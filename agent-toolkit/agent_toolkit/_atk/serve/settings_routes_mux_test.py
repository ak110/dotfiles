"""設定画面のSSH先の操作が、集約した接続（`ssh_mux`）の接続口を受けた時に同じ契約で動くことを確かめる。  pyfltr: allow-comment

非昇格の操作は、ssh-unelevatedの要求の組み立てと結果の解釈を実物のCLIで行い、接続先での実行だけを差し替える。
"""

import base64
import json
import re
import subprocess
import sys

import pytest

from agent_toolkit._atk.serve import settings_routes, ssh_mux, ssh_transport
from agent_toolkit._common import process_tree

_TOKEN = f"{ssh_mux.TOKEN_PREFIX}1"
_SSH_UNELEVATED = [sys.executable, "-c", "from pytools.ssh_unelevated import main; main()"]


@pytest.fixture(autouse=True)
def _mux_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ssh_transport, "control_path", lambda _host, _timeout: _TOKEN)
    monkeypatch.setattr(ssh_transport, "enabled", lambda: True)


def _real_ssh_unelevated(commands: list[list[str]]):
    def run(command, **kwargs):
        commands.append(command)
        assert command[0] == "ssh-unelevated"
        return process_tree.run_with_timeout([*_SSH_UNELEVATED, *command[1:]], **kwargs)

    return run


def _remote_stdout(stdin: bytes, output: bytes, result: dict[str, object]) -> bytes:
    invocation = base64.b64decode(stdin).decode("utf-8")
    run_id = re.search(r"-RunId '([0-9a-f]+)'", invocation)
    assert run_id is not None
    started = f"SSH_UNELEVATED_STARTED:{run_id[1]}\n".encode()
    return started + output + f"\nSSH_UNELEVATED_RESULT:{run_id[1]} {json.dumps(result)}\n".encode()


def test_ssh_operation_runs_on_a_mux_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    channels = []

    def run(command, *, input, timeout):  # noqa: A002  # pylint: disable=redefined-builtin
        channels.append((command, input, timeout))
        return subprocess.CompletedProcess(command, 0, b"{}", b"")

    monkeypatch.setattr(ssh_mux, "run", run)
    monkeypatch.setattr(settings_routes, "run_with_timeout", lambda *_args, **_kwargs: pytest.fail("直接のsshを起動した"))
    assert settings_routes._ssh("host", "atk config update", {"action": "set"}).returncode == 0  # noqa: SLF001  # pylint: disable=protected-access
    [(command, packet, timeout)] = channels
    assert ssh_mux.route(command) == (_TOKEN, "host", "atk config update")
    assert json.loads(packet) == {"action": "set"}
    assert 0 < timeout <= settings_routes._setting_timeout("atk config update", {"action": "set"})  # noqa: SLF001  # pylint: disable=protected-access


@pytest.mark.parametrize(
    ("result", "returncode", "stderr_part"),
    [({"status": "completed", "exit_code": 0}, 0, ""), ({"status": "not_logged_on", "user": "ms"}, 125, "ログオン")],
)
def test_unelevated_operation_keeps_the_ssh_unelevated_contract_on_a_mux_channel(
    monkeypatch: pytest.MonkeyPatch, result: dict[str, object], returncode: int, stderr_part: str
) -> None:
    commands: list[list[str]] = []
    channels = []

    def channel(command, *, input, timeout):  # noqa: A002  # pylint: disable=redefined-builtin
        channels.append(timeout)
        assert ssh_mux.route(command) is not None
        assert command[-1].startswith("powershell -NoProfile -NonInteractive -EncodedCommand ")
        assert input is not None
        return subprocess.CompletedProcess(command, 0, _remote_stdout(input, b'{"settings":{}}', result), b"")

    monkeypatch.setattr(ssh_mux, "run", channel)
    monkeypatch.setattr(settings_routes, "run_with_timeout", _real_ssh_unelevated(commands))
    completed = settings_routes._ssh_unelevated("windows-host", "atk config snapshot --read-only")  # noqa: SLF001  # pylint: disable=protected-access
    assert completed.returncode == returncode
    assert completed.stdout == b'{"settings":{}}'
    assert stderr_part.encode() in completed.stderr
    assert [command[1] for command in commands] == ["--emit-request", "--interpret-result"]
    assert len(channels) == 1


def test_unelevated_timeout_on_a_mux_channel_reports_the_same_unknown_result(monkeypatch: pytest.MonkeyPatch) -> None:
    def channel(command, *, input, timeout):  # noqa: A002, ARG001  # pylint: disable=redefined-builtin,unused-argument
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(ssh_mux, "run", channel)
    monkeypatch.setattr(settings_routes, "run_with_timeout", _real_ssh_unelevated([]))
    completed = settings_routes._ssh_unelevated("windows-host", "atk config update", {"action": "set"})  # noqa: SLF001  # pylint: disable=protected-access
    assert completed.returncode == 124
    assert "実行結果は不明" in completed.stderr.decode("utf-8")


def test_old_ssh_unelevated_without_split_execution_falls_back_to_direct_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = []

    def run(command, **_kwargs):
        commands.append(command)
        if "--emit-request" in command:
            return subprocess.CompletedProcess(command, 2, b"", b"unrecognized arguments: --emit-request")
        return subprocess.CompletedProcess(command, 0, b"ok", b"")

    monkeypatch.setattr(ssh_mux, "run", lambda *_args, **_kwargs: pytest.fail("集約した接続で実行した"))
    monkeypatch.setattr(settings_routes, "run_with_timeout", run)
    assert settings_routes._ssh_unelevated("windows-host", "atk config snapshot --read-only").stdout == b"ok"  # noqa: SLF001  # pylint: disable=protected-access
    assert commands[1][:2] == ["ssh-unelevated", "--timeout"]
    assert "--control-path" not in commands[1]
