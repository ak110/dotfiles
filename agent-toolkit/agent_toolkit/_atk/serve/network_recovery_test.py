import asyncio
import json
import re
import subprocess
import types

import pytest

from agent_toolkit._atk.serve import remote, sessions_models, sessions_remote, settings_routes
from agent_toolkit._atk.serve.plans import remote as plans_remote
from agent_toolkit._common import network_retry


@pytest.mark.parametrize(
    ("runner", "operation", "limit"),
    [(plans_remote.default_ssh_runner, op, 30.0) for op in ("read", "search")]
    + [
        (sessions_remote.default_ssh_runner, op, sessions_models.OPERATION_TIMEOUT_SEC[op]) for op in ("read", "list", "search")
    ],
)
def test_read_runner_retries_disconnected_ssh_with_connection_options(monkeypatch, runner, operation, limit):
    calls = []
    host = "disconnected-host"
    monkeypatch.setitem(remote._remote_pythons, host, "3.15")
    original = network_retry.retry_call_async
    monkeypatch.setattr(
        network_retry, "retry_call_async", lambda function, **kwargs: original(function, initial_delay=0.01, **kwargs)
    )

    async def fake_ssh(argv, timeout):
        calls.append(timeout)
        assert argv[:10] == ["ssh", *remote.SSH_SESSION_OPTIONS, host]
        if len(calls) == 1:
            return 255, b"", b"Connection reset by peer"
        request = re.search("atk-remote-helper-started ([0-9a-f]+)", argv[-3])
        assert request is not None
        key = request[1]
        markers = f"atk-remote-helper-started {key}\natk-remote-helper-finished {key} 0\n"
        return 0, b"worked", markers.encode()

    monkeypatch.setattr(remote, "run_ssh", fake_ssh)
    result = asyncio.run(runner(host, operation, ["test-record"]))
    assert result == "worked"
    assert len(calls) == 2 and 0 < calls[1] < calls[0] <= limit


def test_settings_ssh_retries_only_explicitly_read_only_operations(monkeypatch):
    calls = []
    original = network_retry.retry_call
    monkeypatch.setattr(
        network_retry, "retry_call", lambda function, **kwargs: original(function, initial_delay=0.01, **kwargs)
    )

    def run(argv, **kwargs):
        calls.append((argv, kwargs["timeout"], kwargs["input"]))
        assert argv[1:9] == list(remote.SSH_SESSION_OPTIONS)
        success = argv[-1].endswith("--read-only") and len(calls) == 2
        return subprocess.CompletedProcess(argv, 0 if success else 255, b"{}", b"Connection reset by peer")

    monkeypatch.setattr(settings_routes, "run_with_timeout", run)
    result = settings_routes._ssh("host", "atk config snapshot --read-only")
    assert result.returncode == 0
    assert 0 < calls[1][1] < calls[0][1] <= 20
    assert settings_routes._ssh("host", "atk config update", {"action": "set"}).returncode == 255
    assert len(calls) == 3 and json.loads(calls[-1][2]) == {"action": "set"}


def test_unelevated_settings_read_can_retry_within_one_deadline(monkeypatch):
    calls = []
    original = network_retry.retry_call
    monkeypatch.setattr(
        network_retry, "retry_call", lambda function, **kwargs: original(function, initial_delay=0.01, **kwargs)
    )

    def run(argv, **kwargs):
        assert argv[0] == "ssh-unelevated"
        calls.append(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 255 if len(calls) != 2 else 0, b"{}", b"Connection reset by peer")

    monkeypatch.setattr(settings_routes, "run_with_timeout", run)
    assert settings_routes._ssh_unelevated("host", "atk config snapshot --read-only").returncode == 0
    assert settings_routes._ssh_unelevated("host", "atk config update", {"action": "set"}).returncode == 255
    assert len(calls) == 3 and 0 < calls[1] < calls[0] <= 20 and calls[2] is None


def test_agents_list_rpc_warning_aggregates_timeout_streak(tmp_path, monkeypatch, caplog):
    async def no_response(_op, _args):
        raise TimeoutError("15秒を超過")

    client = types.SimpleNamespace(is_connected=lambda: True, request=no_response)
    state = sessions_models.SessionsState()
    monkeypatch.setitem(state.clients, "host", client)
    started = []

    async def runner(host, op, args):
        started.append((host, op, args))
        return '{"ok": true}'

    ctx = sessions_models.SessionsContext("local", tmp_path, tmp_path, ("host",), runner, state)
    for _ in range(5):
        assert asyncio.run(sessions_remote._remote_call(ctx, "host", "agents-list", {})) == {"ok": True}
    assert len(started) == 5
    assert caplog.text.count("セッション記録のRPCが時間切れ") == 2
    assert "5回（初回:" in caplog.text
