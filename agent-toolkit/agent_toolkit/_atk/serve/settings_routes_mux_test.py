import base64
import json
import re
import subprocess
import sys

import pytest
import quart

from agent_toolkit._atk.serve import settings_routes
from agent_toolkit._atk.serve_config import ServeConfig
from agent_toolkit._atk.ssh import config_access, ssh_mux, ssh_transport
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import process_tree
from agent_toolkit._testing import fixed_responses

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

    def run(command, *, input, timeout):  # noqa: A002
        channels.append((command, input, timeout))
        return subprocess.CompletedProcess(command, 0, b"{}", b"")

    monkeypatch.setattr(ssh_mux, "run", run)
    monkeypatch.setattr(config_access, "run_with_timeout", lambda *_args, **_kwargs: pytest.fail("直接のsshを起動した"))
    assert config_access.run_posix("host", "atk config update", {"action": "set"}).returncode == 0  # noqa: SLF001
    [(command, packet, timeout)] = channels
    assert ssh_mux.route(command) == (_TOKEN, "host", "atk config update")
    assert json.loads(packet) == {"action": "set"}
    assert 0 < timeout <= config_access.setting_timeout("atk config update", {"action": "set"})  # noqa: SLF001


@pytest.mark.parametrize(
    ("result", "returncode", "stderr_part"),
    [({"status": "completed", "exit_code": 0}, 0, ""), ({"status": "not_logged_on", "user": "ms"}, 125, "ログオン")],
)
def test_unelevated_operation_keeps_the_ssh_unelevated_contract_on_a_mux_channel(
    monkeypatch: pytest.MonkeyPatch, result: dict[str, object], returncode: int, stderr_part: str
) -> None:
    commands: list[list[str]] = []
    channels = []

    def channel(command, *, input, timeout):  # noqa: A002
        channels.append(timeout)
        assert ssh_mux.route(command) is not None
        assert command[-1].startswith("powershell -NoProfile -NonInteractive -EncodedCommand ")
        assert input is not None
        return subprocess.CompletedProcess(command, 0, _remote_stdout(input, b'{"settings":{}}', result), b"")

    monkeypatch.setattr(ssh_mux, "run", channel)
    monkeypatch.setattr(config_access, "run_with_timeout", _real_ssh_unelevated(commands))
    completed = config_access.run_unelevated("windows-host", "atk config snapshot --read-only")  # noqa: SLF001
    assert completed.returncode == returncode
    assert completed.stdout == b'{"settings":{}}'
    assert stderr_part.encode() in completed.stderr
    assert [command[1] for command in commands] == ["--emit-request", "--interpret-result"]
    assert len(channels) == 1


def test_unelevated_timeout_on_a_mux_channel_reports_the_same_unknown_result(monkeypatch: pytest.MonkeyPatch) -> None:
    def channel(command, *, input, timeout):  # noqa: A002, ARG001
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(ssh_mux, "run", channel)
    monkeypatch.setattr(config_access, "run_with_timeout", _real_ssh_unelevated([]))
    completed = config_access.run_unelevated("windows-host", "atk config update", {"action": "set"})  # noqa: SLF001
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
    monkeypatch.setattr(config_access, "run_with_timeout", run)
    assert config_access.run_unelevated("windows-host", "atk config snapshot --read-only").stdout == b"ok"  # noqa: SLF001
    assert commands[1][:2] == ["ssh-unelevated", "--timeout"]
    assert "--control-path" not in commands[1]


_LOGGED_ON = {"status": "completed", "exit_code": 1}


@pytest.mark.parametrize("multiplexed", [True, False], ids=["mux", "direct"])
@pytest.mark.parametrize(
    ("output", "result", "expected"),
    [
        (b"", {"status": "not_logged_on", "user": "ms"}, "SSH先でユーザーがログオンしていません"),
        (b"", {"status": "not_started", "task_result": 267011}, "予定タスクが30秒以内に開始しなかった"),
        (
            "ssh-unelevated: 予定タスクの外で起動できなかった".encode(),
            {"status": "no_result", "task_result": 1},
            "予定タスクの外で起動できなかった",
        ),
        (b"", {"status": "error", "message": "disk full"}, "準備か後始末に失敗した: disk full"),
        (b"", None, "開始を確認したが、実行結果は不明"),
        (
            b"ATK_REMOTE_STDERR:" + base64.b64encode("失敗: 設定を読めない\n次の操作: 権限を確かめる\n".encode()) + b"\n",
            _LOGGED_ON,
            "設定を読めない。次の操作: 権限を確かめる",
        ),
        (
            b"ATK_REMOTE_STDERR:" + base64.b64encode(b"Traceback\nRuntimeError: boom") + b"\n",
            _LOGGED_ON,
            "atkの起動を確認してください（終了コード1、Traceback RuntimeError: boom）",
        ),
    ],
    ids=["not-logged-on", "not-started", "no-result", "error", "unknown", "atk", "atk-without-reason"],
)
@pytest.mark.asyncio
async def test_settings_failure_shows_and_logs_its_own_reason(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    multiplexed: bool,
    output: bytes,
    result: dict[str, object] | None,
    expected: str,
) -> None:
    real = _real_ssh_unelevated([])

    def channel(command, *, input, timeout):  # noqa: A002, ARG001
        stdout = _remote_stdout(input, output, result or {})
        return subprocess.CompletedProcess(command, 0, stdout, b"")

    def direct(command, **kwargs):
        prepared = real(["ssh-unelevated", "--emit-request", *command[1:]], **kwargs)
        request = json.loads(prepared.stdout)
        done = channel(command, input=base64.b64decode(request["stdin"]), timeout=1)
        relayed = {"returncode": 0, "stdout": base64.b64encode(done.stdout).decode()}
        arguments = ["ssh-unelevated", "--interpret-result", request["run_id"], *command[1:-1]]
        return real(arguments, **{**kwargs, "input": json.dumps(relayed).encode()})

    monkeypatch.setattr(config_access, "is_posix_host", lambda _host: False)
    monkeypatch.setattr(ssh_mux, "run", channel)
    monkeypatch.setattr(config_access, "run_with_timeout", real if multiplexed else direct)
    if not multiplexed:
        monkeypatch.setattr(ssh_transport, "control_path", lambda _host, _timeout: None)
    app = quart.Quart(__name__)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    sample = settings_routes.retained.Sample()
    await settings_routes.retained.for_app(app).refresh("settings", "host", sample)
    assert sample.error is not None
    for shown in (settings_routes._read_failure_reason(sample.error), caplog.text):  # noqa: SLF001
        assert expected in shown
        assert ("ログオン" in shown) == (result is not None and result["status"] == "not_logged_on")


@pytest.mark.parametrize(
    ("returncode", "stderr"), [(255, "ssh: connect to host: Connection refused"), (127, "atk: command not found")]
)
def test_posix_settings_failure_shows_the_remote_error(monkeypatch: pytest.MonkeyPatch, returncode: int, stderr: str) -> None:
    monkeypatch.setattr(config_access, "is_posix_host", lambda _host: True)
    failed = subprocess.CompletedProcess([], returncode, b"", stderr.encode())
    monkeypatch.setattr(config_access, "run_posix", lambda *_args, **_kwargs: failed)
    with pytest.raises(ValueError, match="接続とSSH先のatkの起動を確認してください") as caught:
        config_access.remote_snapshot("host", read_only=True)
    assert stderr in str(caught.value)


def test_unconfirmed_save_and_wallet_show_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = subprocess.CompletedProcess([], 125, b"", "ssh-unelevated: 予定タスクが開始しなかった\n".encode())
    monkeypatch.setattr(config_access, "run_unelevated", lambda *_args, **_kwargs: failed)
    snapshot = {"settings": {"serve_port": {"read_only": False}}}
    monkeypatch.setattr(config_access, "remote_snapshot", lambda _host: (snapshot, config_access.run_unelevated))
    with pytest.raises(WebInputError, match="結果を確認できません（予定タスクが開始しなかった）"):
        settings_routes._remote_update("host", {"action": "set", "key": "serve_port", "value": "1"})  # noqa: SLF001
    fixed_responses.hosts(monkeypatch, ("host",))
    monkeypatch.setattr(config_access, "is_posix_host", lambda _host: False)
    with pytest.raises(ValueError, match="予定タスクが開始しなかった"):
        config_access.wallet_rpc("host", {})
