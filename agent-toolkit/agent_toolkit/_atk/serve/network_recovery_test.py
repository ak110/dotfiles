import asyncio
import functools
import json
import re
import subprocess
import types
import typing

import pytest
import quart

from agent_toolkit._atk.serve import agent_routes, retained, sessions_models, sessions_remote, shell_routes
from agent_toolkit._atk.serve.plans import remote as plans_remote
from agent_toolkit._atk.serve.plans import views as plans_views
from agent_toolkit._atk.ssh import config_access, remote
from agent_toolkit._common import network_retry


@pytest.mark.parametrize(
    ("diagnostic", "status", "kind"),
    [
        (b"Timeout, server peer not responding.", 503, "timeout"),
        (b"Connection to peer port 22 timed out", 503, "timeout"),
        (b"Control master terminated unexpectedly", 503, "transport"),
        (b"Shared connection to peer closed.", 503, "transport"),
        (b"client_loop: send disconnect: Broken pipe\r\n", 503, "transport"),
        (b"Traceback (most recent call last):\nBrokenPipeError: write failed", 500, "unknown"),
        (b"/home/u/.ssh/config: line 3: Bad configuration option: foo", 500, "unknown"),
        (b"Permission denied (publickey).", 403, "permission"),
        (b"", 503, "temporary"),
        (b"unexpected failure", 503, "temporary"),
    ],
)
def test_ssh_read_failure_preserves_confirmed_reason(diagnostic, status, kind):
    error = remote.RemoteHelperError(255, diagnostic)
    assert remote.read_failure_payload(error) == {"read_failure": status, "read_failure_kind": kind}
    assert error.transient_ssh_failure is (status == 503)


@pytest.mark.parametrize(
    ("failure", "status", "kind"),
    [(ValueError, 500, "unknown"), (ConnectionError, 503, "transport"), (TimeoutError, 503, "timeout")],
)
def test_remote_plan_preview_http_response_preserves_read_failure(failure, status, kind):
    plan_error = plans_views._remote_read_error(failure("内部の診断"))
    response = shell_routes._plan_read_error_response(plan_error)
    assert response.status_code == status
    assert response.headers["X-Atk-Read-Failure"] == kind


def test_legacy_read_failure_keeps_reason_unspecified():
    with pytest.raises(ConnectionError) as failure:
        remote.raise_read_failure(503)
    assert not isinstance(failure.value, TimeoutError)
    assert remote.read_failure_payload(failure.value) == {"read_failure": 503, "read_failure_kind": "temporary"}


@pytest.mark.parametrize("phase", ["before-start", "during-operation", "after-finish"])
@pytest.mark.parametrize(
    "diagnostic",
    [
        b"Connection reset by peer",
        b"Timeout, server peer not responding.",
        b"Control master terminated unexpectedly",
        b"client_loop: send disconnect: Broken pipe",
    ],
)
@pytest.mark.parametrize(
    ("runner", "operation", "limit"),
    [(plans_remote.default_ssh_runner, op, 30.0) for op in ("read", "search")]
    + [
        (sessions_remote.default_ssh_runner, op, sessions_models.OPERATION_TIMEOUT_SEC[op]) for op in ("read", "list", "search")
    ],
)
def test_read_runner_retries_disconnected_ssh_with_connection_options(monkeypatch, runner, operation, limit, diagnostic, phase):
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
        request = re.search("atk-remote-helper-started ([0-9a-f]+)", argv[-1])
        assert request is not None
        start = f"atk-remote-helper-started {request[1]}\n".encode()
        finish = f"atk-remote-helper-finished {request[1]} 0\n".encode()
        if len(calls) == 1:
            received = {"before-start": b"", "during-operation": start, "after-finish": start + finish}[phase]
            return 255, b"partial response", received + diagnostic
        return 0, b"worked", start + finish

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

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    result = config_access.run_posix("host", "atk config snapshot --read-only")
    assert result.returncode == 0
    assert 0 < calls[1][1] < calls[0][1] <= 100
    assert config_access.run_posix("host", "atk config update", {"action": "set"}).returncode == 255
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

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    assert config_access.run_unelevated("host", "atk config snapshot --read-only").returncode == 0
    assert config_access.run_unelevated("host", "atk config update", {"action": "set"}).returncode == 255
    assert len(calls) == 3 and 0 < calls[1] < calls[0] <= 100 and calls[2] is None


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
    caplog.set_level("INFO")
    for _ in range(5):
        assert asyncio.run(sessions_remote._remote_call(ctx, "host", "agents-list", {})) == {"ok": True}
    assert len(started) == 5
    levels = [record.levelname for record in caplog.records if "セッション記録のRPCが時間切れ" in record.getMessage()]
    assert levels == ["INFO", "WARNING", "WARNING"]
    assert "5回（初回:" in caplog.text


@pytest.mark.asyncio
async def test_agents_list_reports_and_recovers_from_a_remote_failure(tmp_path, caplog):
    error: Exception | None = TimeoutError("模擬した通信の期限切れ")

    async def runner(_host, _op, _args):
        await asyncio.sleep(0.001)
        if error is not None:
            raise error
        return json.dumps({"roots": [{"id": "new-root", "engine": "codex", "children": []}], "records": {}})

    state = sessions_models.SessionsState()
    context = sessions_models.SessionsContext("local", tmp_path, tmp_path, ("peer",), runner, state)
    app = quart.Quart(__name__)
    agent_routes.register_agent_routes(app, context, None)
    caplog.set_level("INFO")
    client = app.test_client()
    url = "/api/agents/list?host=peer"
    store = retained.for_app(app)
    sample = store.samples["agents-list", "peer"] = retained.Sample()
    assert await (await client.get(url)).get_json() == {"pending": True}
    await store.refresh("agents-list", "peer", sample)
    for _ in range(3):
        response = await client.get(url)
        assert response.status_code == 503
        assert response.headers["X-Atk-Read-Failure"] == "timeout"
    assert caplog.text.count("模擬した通信の期限切れ") == 1
    error = ValueError("模擬した不正な応答")
    await store.refresh("agents-list", "peer", sample)
    response = await client.get(url)
    assert response.status_code == 500
    assert response.headers["X-Atk-Read-Failure"] == "unknown"
    assert "模擬した不正な応答" in caplog.text
    error = PermissionError("模擬した読み取り拒否")
    await store.refresh("agents-list", "peer", sample)
    response = await client.get(url)
    assert response.status_code == 403
    assert response.headers["X-Atk-Read-Failure"] == "permission"
    error = None
    await store.refresh("agents-list", "peer", sample)
    response = await client.get(url)
    assert response.status_code == 200
    assert (await response.get_json())["roots"][0]["id"] == "new-root"
    assert caplog.text.count("取得が回復しました") == 1
    error = ConnectionError("模擬した切断")
    await store.refresh("agents-list", "peer", sample)
    assert (await client.get(url)).status_code == 200
    for _ in range(3):
        await store.refresh("agents-list", "peer", sample)
        assert (await client.get(url)).status_code == 503
    levels = [record.levelname for record in caplog.records if "模擬した切断" in record.getMessage()]
    assert levels == ["INFO", "WARNING"]
    assert caplog.text.count("取得が回復しました") == 1
    error = None
    await store.refresh("agents-list", "peer", sample)
    assert (await client.get(url)).status_code == 200
    assert caplog.text.count("取得が回復しました") == 2


@pytest.mark.asyncio
async def test_background_read_logs_a_remote_defect_or_an_unreachable_host_once(tmp_path, monkeypatch, caplog):
    failure = {"read_failure": 500, "read_failure_kind": "unknown", "error": "RuntimeError: 模擬原因"}
    outcomes: list[object] = [json.dumps(failure)] * 3

    async def run(*_args, **_kwargs):
        if isinstance(outcome := outcomes.pop(0), Exception):
            raise outcome
        return outcome

    retry = network_retry.retry_call_async
    monkeypatch.setattr(network_retry, "retry_call_async", functools.partial(retry, initial_delay=0.001))
    monkeypatch.setattr(remote, "run_remote_helper", run)
    state = sessions_models.SessionsState()
    context = sessions_models.SessionsContext("local", tmp_path, tmp_path, ("peer",), sessions_remote.default_ssh_runner, state)
    app = quart.Quart(__name__)
    agent_routes.register_agent_routes(app, context, None)
    store = retained.for_app(app)
    sample = retained.Sample()
    caplog.set_level("INFO")
    for _ in range(3):
        await store.refresh("agents-list", "peer", sample)
    [message] = [record.getMessage() for record in caplog.records]
    assert "kind=agents-list host=peer: RuntimeError: 模擬原因" in message and "raise_read_failure" not in message

    caplog.clear()
    outcomes.extend(remote.RemoteHelperError(255, b"ssh: connect: Connection timed out") for _ in range(9))
    for _ in range(3):
        await store.refresh("agents-list", "peer", sample)
    [message] = [record.getMessage() for record in caplog.records]
    assert "Connection timed out" in message and not outcomes


@pytest.mark.parametrize("path", ["/api/sessions/list", "/api/sessions/detail?host=peer&engine=codex&path=/fake.jsonl"])
@pytest.mark.parametrize("mode", ["rpc", "payload", "nonzero"])
@pytest.mark.asyncio
async def test_unknown_helper_diagnostic_reaches_only_server_log(tmp_path, caplog, mode, path):
    cause = "RuntimeError: 模擬原因 token=ghp_" + "x" * 36
    failure = {"read_failure": 500, "read_failure_kind": "unknown", "error": cause}
    recovering = False

    async def runner(_host, _op, _argv):
        if recovering:
            return '{"entries":[],"data":"e30="}'
        if mode == "nonzero":
            raise remote.RemoteHelperError(1, cause.encode())
        return json.dumps(failure)

    state = sessions_models.SessionsState()
    if mode == "rpc":

        async def request(_op, _args):
            return {"ok": True, "entries": [], "data": "e30="} if recovering else {"ok": False, **failure}

        state.clients["peer"] = typing.cast(
            sessions_remote.RemoteSessionClient,
            types.SimpleNamespace(is_connected=lambda: True, watching=True, request=request),
        )
    ctx = sessions_models.SessionsContext("local", tmp_path, tmp_path, ("peer",), runner, state)
    app = quart.Quart(__name__)
    shell_routes.register_session_routes(app, ctx, typing.cast(plans_views.PlansContext, None))
    client = app.test_client()
    for _ in range(2):
        response = await client.get(path)
        if path.endswith("/list"):
            assert response.status_code == 200
            assert (await response.get_json())["warnings"][0]["retryable"] == "false"
        else:
            assert response.status_code == 500
            assert response.headers["X-Atk-Read-Failure"] == "unknown"
        assert "模擬原因" not in await response.get_data(as_text=True)
    assert caplog.text.count("模擬原因") == 1
    assert "RuntimeError:" in caplog.text and "ghp_" not in caplog.text
    recovering = True
    await sessions_remote._remote_call(ctx, "peer", "list" if path.endswith("/list") else "read", {"path": "/fake.jsonl"})
    assert not state.read_diagnostics


@pytest.mark.parametrize(
    ("phase", "reason", "rc", "reported_rc", "status", "kind"),
    [
        ("before-start", b"Connection reset by peer", 255, 0, 503, "transport"),
        ("during-operation", b"Connection reset by peer", 255, 0, 503, "transport"),
        ("after-finish", b"Connection reset by peer", 255, 0, 503, "transport"),
        ("after-finish", b"unexpected diagnostic", 255, 0, 503, "temporary"),
        ("after-finish", b"", 255, 0, 503, "temporary"),
        ("after-finish", b"Connection reset by peer", 255, 255, 500, "unknown"),
        ("before-start", b"Permission denied (publickey).", 255, 0, 403, "permission"),
    ],
)
@pytest.mark.asyncio
async def test_shared_ssh_result_classification_does_not_retry_a_write(
    monkeypatch, phase, reason, rc, reported_rc, status, kind
):
    host = "test-host"
    calls = []
    monkeypatch.setitem(remote._remote_pythons, host, "3.15")

    async def fake_options(_host, options, timeout):
        return options, timeout, None

    async def fail(argv, timeout):
        calls.append(timeout)
        request = re.search("atk-remote-helper-started ([0-9a-f]+)", argv[-1])
        assert request is not None
        started = f"atk-remote-helper-started {request[1]}\n".encode()
        finished = f"atk-remote-helper-finished {request[1]} {reported_rc}\n".encode()
        received = {"before-start": b"", "during-operation": started, "after-finish": started + finished}[phase]
        return rc, b"partial response", received + reason

    monkeypatch.setattr(remote, "_shared_ssh_options", fake_options)
    monkeypatch.setattr(remote, "run_ssh", fail)
    with pytest.raises(remote.RemoteHelperError) as error:
        await remote.run_remote_helper("pass", host, "write", [], ssh_options=(), timeout=8)
    assert remote.read_failure_payload(error.value) == {"read_failure": status, "read_failure_kind": kind}
    assert len(calls) == 1
    if status != 503:
        with pytest.raises(remote.RemoteHelperError) as error:
            await remote.run_remote_read("pass", host, "read", [], timeout=8)
        assert remote.read_failure_payload(error.value) == {"read_failure": status, "read_failure_kind": kind}
        assert len(calls) == 2
