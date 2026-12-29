import asyncio
import base64
import json
import re
import subprocess
import threading

import pytest
import quart

from agent_toolkit._atk import config_screen, config_stage_models, git_sync
from agent_toolkit._atk.loop_state import service as loop_service
from agent_toolkit._atk.serve import retained, settings_routes, shell_routes
from agent_toolkit._atk.serve_config import ServeConfig
from agent_toolkit._atk.ssh import config_access, ssh_transport
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import network_retry, usage_settings
from agent_toolkit._common.next_action import ActionableError, for_error, with_next_action
from agent_toolkit._common.rejection import Check
from agent_toolkit._testing import fixed_responses


@pytest.fixture(autouse=True)
def _short_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    original = network_retry.retry_call
    monkeypatch.setattr(
        network_retry, "retry_call", lambda function, **kwargs: original(function, initial_delay=0.01, **kwargs)
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_posix_probe_keeps_snapshot_show_and_update_on_ssh(monkeypatch, legacy):
    calls = []

    def run(command, **_kwargs):
        assert command[0] == "ssh"
        operation = command[-1]
        calls.append(operation)
        if operation == "uname -s":
            return subprocess.CompletedProcess(command, 0, b"Linux\n", b"")
        if operation == "atk config snapshot":
            return subprocess.CompletedProcess(command, 2 if legacy else 0, b'{"settings":{"serve_host":{}}}', b"")
        if operation == "atk config show":
            return subprocess.CompletedProcess(command, 0, b"serve_host old\n", b"")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    settings_routes._remote_update("host", {"action": "set", "key": "serve_host", "value": "localhost"})  # noqa: SLF001
    assert calls == ["uname -s", "atk config snapshot"] + (
        ["atk config show", "atk config set serve_host localhost"] if legacy else ["atk config update"]
    )


@pytest.mark.parametrize("update_status", [0, 124])
def test_windows_runs_snapshot_and_update_only_on_the_unelevated_route(monkeypatch, update_status):
    payload = {"action": "set", "key": "serve_host", "value": "日本語 & | % ^"}
    calls = []

    def run(command, **kwargs):
        calls.append(command[0])
        data = kwargs["input"]
        if command[0] == "ssh":
            assert command[-1] == "uname -s"
            return subprocess.CompletedProcess(command, 1, b"", b"uname unavailable")
        assert command[0] == "ssh-unelevated"
        assert command[-3:] == ["--", "windows-host", "-"]
        assert b"exit $global:LASTEXITCODE" in data
        if b"'snapshot'" in data:
            return subprocess.CompletedProcess(command, 0, b'{"settings":{"serve_host":{}}}', b"")
        assert b"'update'" in data
        marker = re.search(rb"FromBase64String\('([^']+)'\)", data)
        assert marker is not None
        assert json.loads(base64.b64decode(marker[1])) == payload
        return subprocess.CompletedProcess(command, update_status, b"", b"")

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    if update_status:
        with pytest.raises(ValueError, match="保存"):
            settings_routes._remote_update("windows-host", payload)  # noqa: SLF001
    else:
        settings_routes._remote_update("windows-host", payload)  # noqa: SLF001
    assert calls == ["ssh", "ssh-unelevated", "ssh-unelevated"]


def test_unrecognized_host_runs_legacy_operations_only_on_the_unelevated_route(monkeypatch):
    operations = []

    def run(command, **kwargs):
        if command[0] == "ssh":
            assert command[-1] == "uname -s"
            return subprocess.CompletedProcess(command, 0, b"MSYS_NT-10.0\n", b"")
        assert command[0] == "ssh-unelevated"
        operation = kwargs["input"].splitlines()[2]
        operations.append(operation)
        if b"'snapshot'" in operation:
            return subprocess.CompletedProcess(command, 2, b"", b"")
        if b"'show'" in operation:
            return subprocess.CompletedProcess(command, 0, b"serve_host old\n", b"")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    settings_routes._remote_update("host", {"action": "set", "key": "serve_host", "value": "localhost"})  # noqa: SLF001
    assert operations == [
        b"$atkArgs = @('config', 'snapshot')",
        b"$atkArgs = @('config', 'show')",
        b"$atkArgs = @('config', 'set', 'serve_host', 'localhost')",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("disconnect", [False, True])
async def test_remote_save_timeout_only_instructs_to_read_the_current_value(monkeypatch, windows, disconnect):
    writes = []

    def run(command, **kwargs):
        if command[-1] == "uname -s":
            return subprocess.CompletedProcess(command, 1 if windows else 0, b"Linux\n", b"")
        if command[-1] == "atk config snapshot" or windows and b"'snapshot'" in kwargs["input"]:
            return subprocess.CompletedProcess(command, 0, b'{"settings":{"claude_code_mode":{}}}', b"")
        writes.append(command)
        if disconnect:
            return subprocess.CompletedProcess(command, 255, b"", b"Connection reset by peer")
        if windows:
            return subprocess.CompletedProcess(command, 124, b"", b"")
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    fixed_responses.hosts(monkeypatch, ("host",))
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))

    response = await app.test_client().post(
        "/api/settings?host=host", json={"action": "set", "key": "claude_code_mode", "value": "false"}
    )
    assert len(writes) == 1
    assert response.status_code == 400
    assert await response.get_json() == {
        "error": "保存処理の結果を確認できません",
        "next_action": "設定画面を再読み込みし、SSH先の現在の値を確認する",
    }


@pytest.mark.parametrize("save", [False, True])
def test_ssh_probe_connection_failure_does_not_try_unelevated(monkeypatch, save):
    def run(command, **_kwargs):
        assert command[0] == "ssh"
        assert command[-1] == "uname -s"
        return subprocess.CompletedProcess(command, 255, b"", b"Connection refused")

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    with pytest.raises(settings_routes.WebInputError) as result:
        if save:
            settings_routes._remote_update("host", {"action": "set", "key": "serve_host", "value": "localhost"})  # noqa: SLF001
        else:
            config_access.remote_snapshot("host")  # noqa: SLF001
    assert result.value.next_action == "接続先とSSHの接続を確認する"


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize(
    ("payload", "shared"),
    [
        ({"action": "set", "key": "claude_code_mode", "value": "false"}, True),
        ({"action": "set", "key": "serve_port", "value": "25000"}, False),
        ({"action": "temporary-clear"}, False),
    ],
)
def test_remote_settings_limit_covers_shared_git_update_without_extending_reads(monkeypatch, windows, payload, shared):
    calls = []

    def run(command, **kwargs):
        if command[-1] == "uname -s":
            return subprocess.CompletedProcess(command, 1 if windows else 0, b"Linux\n", b"")
        duration = int(command[2]) if windows else kwargs["timeout"]
        calls.append(duration)
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 0, b'{"settings":{"claude_code_mode":{},"serve_port":{}}}', b"")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    settings_routes._remote_update("host", payload)  # noqa: SLF001
    assert len(calls) == 2
    assert calls[0] == 20
    if shared:
        assert calls[1] > git_sync.LOCK_WAIT_TIMEOUT_SECONDS + git_sync.LOCK_HOLD_TIMEOUT_SECONDS
    else:
        assert calls[1] == calls[0]


def test_remote_process_loop_service_save_waits_for_the_service_and_returns_its_reason(monkeypatch):
    calls = []

    def run(command, **kwargs):
        if command[-1] == "uname -s":
            return subprocess.CompletedProcess(command, 0, b"Linux\n", b"")
        calls.append(kwargs["timeout"])
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 0, b'{"settings":{"process_loop_service":{}}}', b"")
        stderr = "失敗: process-loopが既に端末から稼働している（PID 7）\n次の操作: atk wi process-loop stopで止める\n"
        return subprocess.CompletedProcess(command, 2, b"", stderr.encode("utf-8"))

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    payload = {"action": "set", "key": "process_loop_service", "value": "true"}
    with pytest.raises(WebInputError) as caught:
        settings_routes._remote_update("host", payload)  # noqa: SLF001
    assert caught.value.reason == "process-loopが既に端末から稼働している（PID 7）"
    assert caught.value.next_action == "atk wi process-loop stopで止める"
    assert calls[1] > loop_service.SAVE_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["", "host"])
@pytest.mark.parametrize(("value", "code"), [("claude:haiku", "missing_candidates"), ("claude:haiku,codex:luna", None)])
async def test_refused_stage_models_say_whether_a_candidate_is_missing(monkeypatch, host, value, code):
    def run(command, **_kwargs):
        if command[-1] == "uname -s":
            return subprocess.CompletedProcess(command, 0, b"Linux\n", b"")
        if command[-1] == "atk config snapshot":
            return subprocess.CompletedProcess(command, 0, b'{"settings":{"execute_models":{}}}', b"")
        return subprocess.CompletedProcess(command, 2, b"", "失敗: 言い換えた理由\n次の操作: 直す\n".encode())

    def refuse(payload):
        config_stage_models.check_new_candidates(payload["key"], payload["value"])
        raise WebInputError("ほかの理由", next_action="直す")

    monkeypatch.setattr(config_stage_models, "_connection_levels", lambda *_args: (["medium"], ""))
    monkeypatch.setattr(config_screen, "update_settings", refuse)
    monkeypatch.setattr(config_access, "run_with_timeout", run)
    fixed_responses.hosts(monkeypatch, ("host",))
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    response = await app.test_client().post(
        f"/api/settings?host={host}", json={"action": "set", "key": "execute_models", "value": value}
    )
    assert response.status_code == 400
    assert (await response.get_json()).get("code") == code


@pytest.mark.parametrize("supported", [True, False])
def test_background_snapshot_never_falls_back_to_legacy_reads(monkeypatch, supported):
    calls = []

    def run(command, **_kwargs):
        operation = command[-1]
        calls.append(operation)
        if operation == "uname -s":
            return subprocess.CompletedProcess(command, 0, b"Linux\n", b"")
        if operation == "atk config snapshot --help":
            return subprocess.CompletedProcess(command, 0, b"usage: atk config snapshot", b"")
        assert operation == "atk config snapshot --read-only"
        return subprocess.CompletedProcess(command, 0 if supported else 2, b'{"settings":{}}', b"")

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    if supported:
        snapshot, _runner = config_access.remote_snapshot("host", read_only=True)  # noqa: SLF001
        assert snapshot == {"settings": {}}
    else:
        with pytest.raises(config_access.ReadOnlyUnsupported):  # noqa: SLF001
            config_access.remote_snapshot("host", read_only=True)  # noqa: SLF001
    assert calls == ["uname -s", "atk config snapshot --read-only"] + ([] if supported else ["atk config snapshot --help"])


@pytest.mark.asyncio
async def test_startup_prefetches_unselected_hosts_without_migrating_them(monkeypatch):
    calls = []
    fixed_responses.hosts(monkeypatch, ("current", "legacy"))
    monkeypatch.setattr(settings_routes.config_screen, "settings_snapshot", lambda *_args, **_kwargs: {"settings": {}})

    def run(command, **_kwargs):
        host, operation = command[-2:]
        calls.append((host, operation))
        if operation == "uname -s":
            return subprocess.CompletedProcess(command, 0, b"Linux\n", b"")
        if operation == "atk config snapshot --help":
            return subprocess.CompletedProcess(command, 0, b"usage: atk config snapshot", b"")
        assert operation == "atk config snapshot --read-only"
        return subprocess.CompletedProcess(command, 0 if host == "current" else 2, b'{"settings":{}}', b"")

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    await app.startup()
    try:
        client = app.test_client()
        assert (await client.get("/api/settings")).status_code == 200
        while True:
            states = {
                name: (await (await client.get(f"/api/settings?host={name}&selection=1")).get_json())["settings_state"]
                for name in ("current", "legacy")
            }
            if states == {"current": "ready", "legacy": "legacy"}:
                break
            await asyncio.sleep(0.01)
        count = len(calls)
        cached = await (await client.get("/api/settings?host=current&background=1")).get_json()
        assert cached["settings"] == {}
        assert len(calls) == count
        assert set(calls) == {
            (host, operation) for host in ("current", "legacy") for operation in ("uname -s", "atk config snapshot --read-only")
        } | {("legacy", "atk config snapshot --help")}
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_selection_joins_one_read_and_saves_only_over_the_displayed_value(monkeypatch):
    host = "current"
    endpoint = f"/api/settings?host={host}"
    release = threading.Event()
    started = asyncio.Event()
    loop = asyncio.get_running_loop()
    reads: list[str] = []
    saved = {"serve_host": "shown"}
    updates: list[dict] = []
    fixed_responses.hosts(monkeypatch, (host,))

    def snapshot(target, *, read_only=False):
        reads.append(target)
        if read_only:
            loop.call_soon_threadsafe(started.set)
            assert release.wait()
        return {"settings": {"serve_host": {"saved": saved["serve_host"]}}}, config_access.run_posix  # noqa: SLF001

    def run(command, **kwargs):
        payload = json.loads(kwargs["input"])
        updates.append(payload)
        saved["serve_host"] = payload["value"]
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    monkeypatch.setattr(config_access, "run_with_timeout", run)
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    await app.startup()
    try:
        client = app.test_client()
        try:
            await started.wait()
            initial = await (await client.get(endpoint + "&selection=1")).get_json()
            assert initial["settings_state"] == "pending"
            assert "settings" not in initial
        finally:
            release.set()
        while (ready := await (await client.get(endpoint + "&selection=1")).get_json())["settings_state"] == "pending":
            await asyncio.sleep(0.01)
        assert ready["settings_state"] == "ready"
        assert reads == [host]
        payload = {"action": "set", "key": "serve_host", "value": "first"}
        assert (await client.post(endpoint, json={**payload, "expected": "shown"})).status_code == 200
        stale = await client.post(endpoint, json={**payload, "value": "second", "expected": "shown"})
        assert stale.status_code == 409
        assert (await stale.get_json())["error"] == "保存値が他で変更されました。最新の保存値: first"
        assert (await client.post(endpoint, json={**payload, "value": "second", "expected": "first"})).status_code == 200
        assert [update["value"] for update in updates] == ["first", "second"]
        assert all("expected" not in update for update in updates)
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_remote_read_failure_reason_is_returned_for_the_host_row(monkeypatch):
    fixed_responses.hosts(monkeypatch, ("offline",))

    def snapshot(_target, **_kwargs):
        raise WebInputError("SSH先に接続できません", next_action="接続先とSSHの接続を確認する")

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    await app.startup()
    try:
        client = app.test_client()
        selected = await (await client.get("/api/settings?host=offline&selection=1")).get_json()
        while selected["settings_state"] == "pending":
            await asyncio.sleep(0.01)
            selected = await (await client.get("/api/settings?host=offline&selection=1")).get_json()
        assert selected["settings_state"] == "error"
        assert selected["automatic_errors"] == {"offline": "SSH先に接続できません。接続先とSSHの接続を確認する"}
    finally:
        await app.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("windows", "phase"),
    [
        (windows, phase)
        for windows in (False, True)
        for phase in ("connect-timeout", "connect-failure", "lost-result", "success")
    ]
    + [(True, "wrapper-marker-lost")],
)
async def test_settings_save_distinguishes_unsent_from_unconfirmed_and_never_replays(monkeypatch, windows, phase):
    acquisitions = []
    saved = "old"
    updates = 0
    dispatches = 0

    def connect(host, timeout):
        acquisitions.append((host, timeout))
        if len(acquisitions) == 3:
            if phase == "connect-timeout":
                raise subprocess.TimeoutExpired(["ssh"], timeout)
            if phase == "connect-failure":
                raise subprocess.CalledProcessError(255, ["ssh"], stderr=b"Connection refused")
        return "/managed/socket"

    def run(command, **kwargs):
        nonlocal updates, saved, dispatches
        if command[-1] == "uname -s":
            return subprocess.CompletedProcess(command, 1 if windows else 0, b"Linux\n", b"")
        if command[-1].startswith("atk config snapshot") or windows and b"'snapshot'" in kwargs["input"]:
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"settings": {"serve_host": {"saved": saved}}}).encode(), b""
            )
        assert (command[0] == "ssh-unelevated") == windows
        assert ("--control-path" if windows else "-S") in command
        dispatches += 1
        updates += 1
        saved = "new"
        failure = 255 if phase == "wrapper-marker-lost" or not windows else 125
        return subprocess.CompletedProcess(
            command, failure if phase in {"lost-result", "wrapper-marker-lost"} and updates == 1 else 0
        )

    monkeypatch.setattr(ssh_transport, "control_path", connect)
    monkeypatch.setattr(config_access, "run_with_timeout", run)
    fixed_responses.hosts(monkeypatch, ("host",))
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    client = app.test_client()
    payload = {"action": "set", "key": "serve_host", "value": "new"}
    response = await client.post("/api/settings?host=host", json=payload)
    result = await response.get_json()
    if phase.startswith("connect-"):
        assert (response.status_code, updates, dispatches) == (400, 0, 0)
        assert "送信されませんでした" in result["error"]
    elif phase in {"lost-result", "wrapper-marker-lost"}:
        assert (response.status_code, updates, dispatches) == (400, 1, 1)
        assert result == {
            "error": "保存処理の結果を確認できません",
            "next_action": "設定画面を再読み込みし、SSH先の現在の値を確認する",
        }
    else:
        assert (response.status_code, updates) == (200, 1)
    await app.startup()
    try:
        while (read := await client.get("/api/settings?host=host")).status_code == 503:
            await asyncio.sleep(0.01)
    finally:
        await app.shutdown()

    assert read.status_code == 200
    assert (await read.get_json())["settings"]["serve_host"]["saved"] == saved
    before = updates
    assert (await client.post("/api/settings?host=host", json=payload)).status_code == 200
    assert updates == before + 1


# test-copy-contract: sshの起動に渡す起動フラグを確かめ、外すとコンソールなしのatk serveがsshごとに端末のタブを開く退行を防ぐ。
def test_settings_ssh_passes_creationflags(monkeypatch):
    seen = []

    def run(command, **kwargs):
        seen.append(kwargs.get("creationflags"))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    monkeypatch.setattr(
        config_access,
        "_run_setting_attempts",
        lambda host, operation, payload, timeout, launch: launch(None, timeout),
    )

    assert config_access.run_posix("host", "uname -s").returncode == 0  # noqa: SLF001
    assert seen == [config_access.SSH_CREATIONFLAGS]


@pytest.mark.parametrize(("uname", "expected"), [(b"Linux\n", "ssh"), (b"", "unelevated")], ids=["posix", "windows"])
def test_run_remote_atk_writes_unelevated_on_windows(monkeypatch: pytest.MonkeyPatch, uname: bytes, expected: str) -> None:
    calls: list[tuple[str, str, str, int | None]] = []

    def ssh(host: str, operation: str, _payload: object = None, *, timeout: int | None = None):
        calls.append(("ssh", host, operation, timeout))
        return subprocess.CompletedProcess([], 0 if operation != "uname -s" or uname else 1, uname, b"")

    def unelevated(host: str, operation: str, _payload: object = None, *, timeout: int | None = None):
        calls.append(("unelevated", host, operation, timeout))
        return subprocess.CompletedProcess([], 0, b"", b"")

    monkeypatch.setattr(config_access, "run_posix", ssh)
    monkeypatch.setattr(config_access, "run_unelevated", unelevated)
    assert config_access.run_remote_atk("host", "atk wi list --count", timeout=180).returncode == 0
    assert calls[-1] == (expected, "host", "atk wi list --count", 180)


@pytest.mark.parametrize("version", ["legacy", "snapshot", "current"])
def test_remote_temporary_remove_never_becomes_clear_all(monkeypatch, tmp_path, version):
    key = "claude_code_mode"
    other = "codex_payg_weekly_budget_usd"
    deadline = "2099-03-04T12:00:03+09:00"
    usage = settings_routes.config_screen.config_usage
    monkeypatch.setattr(usage_settings.state_paths, "state_dir", lambda: tmp_path)
    usage.update_temporary(key, "true", deadline)
    usage.update_temporary(other, "5", deadline)
    snapshot = {"legacy": version == "legacy", "settings": {key: {"read_only": False}}}
    if version == "current":
        snapshot["temporary"] = {"individual": True}

    def run(host, operation, payload):
        assert host == "sample" and operation == "atk config update"
        assert payload["action"] in {"temporary-value", "temporary-remove"}
        settings_routes.config_screen.update_settings(payload)
        return subprocess.CompletedProcess(operation, 0)

    monkeypatch.setattr(config_access, "remote_snapshot", lambda _host: (snapshot, run))
    edit = {"action": "temporary-value", "key": key, "value": "false"}
    remove = {"action": "temporary-remove", "key": key}
    if version != "current":
        for action in (edit, remove):
            with pytest.raises(ValueError, match="SSH先のatkを更新"):
                settings_routes._remote_update("sample", action)  # noqa: SLF001
        assert usage.temporary_settings() == {key: "true", other: "5"}
    else:
        settings_routes._remote_update("sample", edit)  # noqa: SLF001
        assert usage.temporary_settings() == {key: "false", other: "5"}
        settings_routes._remote_update("sample", remove)  # noqa: SLF001
        assert usage.temporary_settings() == {other: "5"}
    assert usage.read_settings()["until"] == deadline


@pytest.mark.asyncio
async def test_temporary_actions_do_not_allow_retired_keys_or_account_writes(monkeypatch):
    sent = []
    fixed_responses.hosts(monkeypatch, ("host",))
    monkeypatch.setattr(settings_routes, "_remote_update", lambda *args: sent.append(args))
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    client = app.test_client()
    for action in ("temporary", "temporary-value", "temporary-remove"):
        for key in (
            *settings_routes.config_settings.MODEL_DEFAULTS,
            "codex_fast_mode",
            "claude_usage_limit_wait",
            "codex_usage_limit_wait",
        ):
            response = await client.post("/api/settings?host=host", json={"action": action, "key": key, "value": "true"})
            assert response.status_code == 400
    for key in settings_routes.config_settings.ACCOUNT_SETTING_ENGINE:
        response = await client.post("/api/settings?host=host", json={"action": "set", "key": key, "value": "true"})
        assert response.status_code == 400
    assert not sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("remote", "raised", "next_action"),
    [
        *(
            (remote, raised, next_action)
            for remote in (False, True)
            for raised, next_action in (
                (ValueError(Check.MISTAKE.explain("0以上の数値（USD）、またはunlimitedで指定する")), None),
                (
                    ActionableError("難読化した設定値を復元できない", next_action="その設定の値を入力し直して保存する"),
                    "入力し直して",
                ),
            )
        ),
        (False, PermissionError(13, "Permission denied", "config.json"), "`config.json`の有無と"),
        (False, TypeError("unhashable type"), "画面を再読み込みし"),
    ],
    ids=["explained", "own_action", "remote_explained", "remote_own_action", "file", "unexpected"],
)
async def test_a_refused_save_shows_an_action_only_when_the_reason_does_not_tell_it(monkeypatch, raised, next_action, remote):
    def refuse(*_args, **_kwargs):
        raise raised

    def run(_host, operation, _body):
        text = with_next_action(f"失敗: {raised}", for_error(raised, hint="今の値は`atk config show`で確かめる"))
        return subprocess.CompletedProcess(operation, 2, b"", text.encode())

    monkeypatch.setattr(config_screen, "update_settings", refuse)
    fixed_responses.hosts(monkeypatch, ("peer",))
    monkeypatch.setattr(config_access, "remote_snapshot", lambda _host: ({"settings": {"serve_host": {}}}, run))
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    response = await app.test_client().post(
        "/api/settings" + ("?host=peer" if remote else ""), json={"action": "set", "key": "serve_host", "value": "x"}
    )
    result = await response.get_json()
    assert response.status_code == 400
    assert result["error"] == str(raised).partition("\n")[0]
    if next_action is None:
        assert "next_action" not in result
    else:
        assert next_action in result["next_action"] and "理由に示した" not in result["next_action"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [True, False])
@pytest.mark.parametrize("action", ["set", "temporary", "temporary-value"])
async def test_stage_model_save_reports_only_the_destination_diagnosis(monkeypatch, reject, action):
    key = "chores_fast_models"
    candidate = "claude:future/high"
    payload = {"action": action, "key": key, "value": candidate}
    calls = []

    def run(host, operation, body):
        calls.append((host, operation, body))
        if reject:
            err = (
                f"警告: {key} の一覧なし\n次の操作: モデル名を確認する\n"
                f"失敗: {key} の {candidate} は非対応です。使える値: low\n次の操作: 候補を直す"
            )
        else:
            err = f"内部の診断\n警告: {key} の {candidate} は未確認です\n次の操作: モデル名を確認する"
        return subprocess.CompletedProcess(operation, 2 if reject else 0, b"", err.encode())

    fixed_responses.hosts(monkeypatch, ("peer",))
    monkeypatch.setattr(
        config_access, "remote_snapshot", lambda host: ({"settings": {key: {}}, "temporary": {"individual": True}}, run)
    )
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    response = await app.test_client().post("/api/settings?host=peer", json=payload)
    assert calls == [("peer", "atk config update", payload)]
    result = await response.get_json()
    if reject:
        assert response.status_code == 400
        assert candidate in result["error"] and "low" in result["error"]
        assert result["next_action"] == "候補を直す"
    else:
        assert response.status_code == 200
        assert result == {"saved": True, "warning": f"警告: {key} の {candidate} は未確認です"}


@pytest.mark.asyncio
async def test_refresh_rejects_removed_host(monkeypatch):
    fixed_responses.hosts(monkeypatch, ("current",))
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    client = app.test_client()

    response = await client.post("/api/settings/refresh?host=removed")

    assert response.status_code == 400
    result = await response.get_json()
    assert "remote_hosts" in result["error"] and result["next_action"]
    assert result == await (await client.get("/api/settings?host=removed")).get_json()


@pytest.mark.asyncio
async def test_hosts_changed_outside_the_screen_are_read_without_a_restart(monkeypatch):
    saved = ("old",)
    reads: list[str] = []
    monkeypatch.setattr(config_access, "remote_hosts", lambda: saved)
    monkeypatch.setattr(settings_routes.config_screen, "settings_snapshot", lambda *_args, **_kwargs: {"settings": {}})

    def snapshot(target, **_kwargs):
        reads.append(target)
        if target == "offline":
            raise WebInputError("SSH先に接続できません", next_action="接続先とSSHの接続を確認する")
        return {"settings": {}}, None

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    observations = settings_routes.retained.for_app(app)
    client = app.test_client()

    async def state_of(host: str) -> str:
        while True:
            selected = await (await client.get(f"/api/settings?host={host}&selection=1")).get_json()
            if (state := selected["settings_state"]) != "pending":
                return state
            await asyncio.sleep(0.01)

    await app.startup()
    try:
        assert await state_of("old") == "ready"
        saved = ("new", "offline", "old")
        assert [await state_of(host) for host in saved] == ["ready", "error", "ready"]
        assert reads.count("old") == 1

        removed = observations.samples["settings", "old"].task
        saved = ("new",)
        await observations.reread("local-settings", "")
        assert removed is not None and removed.done()
        assert {host for kind, host in observations.samples if kind == "settings"} == {"new"}

        saved = ("later", "new")
        assert (await client.post("/api/settings/refresh?host=later")).status_code == 200
        while observations.get("settings", "later").value is None:
            await asyncio.sleep(0.01)
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_retry_remote_snapshot_does_not_replay_previous_timeout(monkeypatch, caplog):
    fixed_responses.hosts(monkeypatch, ("host",))
    app = quart.Quart(__name__)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    observations = settings_routes.retained.for_app(app)
    sample = settings_routes.retained.Sample()
    observations.samples["settings", "host"] = sample
    client = app.test_client()
    url = "/api/settings?host=host&selection=1"

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["ssh-unelevated", "--interpret-result", "private-input"], 30)

    monkeypatch.setattr(config_access, "remote_snapshot", timeout)
    await observations.refresh("settings", "host", sample)
    assert "非昇格の結果受信" in caplog.text and "private-input" not in caplog.text
    assert (await (await client.get(url)).get_json())["settings_state"] == "error"
    await client.post("/api/settings/refresh?host=host")
    assert sample.wake.is_set()
    assert (await (await client.get(url)).get_json())["settings_state"] == "pending"
    fixed_responses.snapshot(monkeypatch, {"settings": {}})
    await observations.refresh("settings", "host", sample)
    assert (await (await client.get(url)).get_json())["settings_state"] == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "logged"),
    [
        ("SSH接続の準備", "SSH先に接続できません ← TimeoutExpired: 5.0秒"),
        ("非昇格の設定取得", "非昇格の設定取得が時間内に"),
    ],
)
async def test_snapshot_timeout_logs_stage_without_payload(monkeypatch, caplog, stage, logged):
    app = quart.Quart(__name__)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    observations = settings_routes.retained.for_app(app)
    sample = settings_routes.retained.Sample()
    monkeypatch.setattr(config_access, "is_posix_host", lambda _host: False)

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["ssh", "private-input"], 5)

    if stage == "SSH接続の準備":
        monkeypatch.setattr(config_access.ssh_transport, "control_path", timeout)
    else:
        failure = subprocess.CompletedProcess([], 124, b"private-input", b"private-input")
        monkeypatch.setattr(config_access, "run_unelevated", lambda *_args: failure)
    await observations.refresh("settings", "host", sample)
    assert sample.error is not None
    assert logged in caplog.text and "private-input" not in caplog.text


@pytest.mark.asyncio
async def test_single_periodic_failure_keeps_the_previous_settings(monkeypatch, caplog):
    fixed_responses.hosts(monkeypatch, ("host",))
    app = quart.Quart(__name__)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    observations = settings_routes.retained.for_app(app)
    sample = observations.samples["settings", "host"] = settings_routes.retained.Sample()
    published = []

    async def publish(kind, host):
        published.append((kind, host))

    monkeypatch.setattr(observations, "publish", publish)
    client = app.test_client()
    outcomes = iter(["old", None, None, "new"])

    def snapshot(*_args, **_kwargs):
        if (value := next(outcomes)) is None:
            raise subprocess.TimeoutExpired(["ssh", "uname -s"], 5)
        return {"settings": {"serve_host": {"saved": value}}}, None

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    caplog.set_level("INFO")
    states = []
    for _ in range(4):
        published.clear()
        await observations.refresh("settings", "host", sample)
        assert published == [("settings", "host")]
        data = await (await client.get("/api/settings?host=host&selection=1")).get_json()
        states.append((data["settings_state"], data["settings"]["serve_host"]["saved"], list(data["automatic_errors"])))
    assert states == [("ready", "old", []), ("ready", "old", []), ("error", "old", ["host"]), ("ready", "new", [])]
    assert [record.levelname for record in caplog.records if "時間切れ" in record.getMessage()] == ["INFO", "WARNING"]


@pytest.mark.asyncio
async def test_refresh_after_a_hidden_failure_keeps_the_displayed_value(monkeypatch):
    fixed_responses.hosts(monkeypatch, ("host",))
    app = quart.Quart(__name__)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    observations = settings_routes.retained.for_app(app)
    sample = settings_routes.retained.Sample(value={"settings": {}}, error=OSError("切断"), failures=1)
    observations.samples["settings", "host"] = sample
    client = app.test_client()
    await client.post("/api/settings/refresh?host=host")
    assert sample.wake.is_set()
    data = await (await client.get("/api/settings?host=host&selection=1")).get_json()
    assert data["settings_state"] == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [True, False])
async def test_table_repair_checks_expected_at_destination(monkeypatch, remote):
    key = "account_settings"
    shown = "{"
    settings_routes.config_settings.save_config({key: shown})
    fixed_responses.hosts(monkeypatch, ("host",))
    update = config_screen.update_settings

    def save_after_another_writer(payload):
        settings_routes.config_settings.save_config({key: "{}"})
        update(payload)

    def run(_host, operation, payload):
        assert operation == "atk config update"
        try:
            save_after_another_writer(payload)
        except ActionableError as error:
            return subprocess.CompletedProcess(operation, 2, b"", f"失敗: {error.message}".encode())
        return subprocess.CompletedProcess(operation, 0)

    monkeypatch.setattr(config_access, "remote_snapshot", lambda _host: ({"settings": {key: {"saved": shown}}}, run))
    monkeypatch.setattr(config_screen, "update_settings", save_after_another_writer)
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    payload = {"action": "set", "key": key, "value": '{"codex:a":{"codex_auto_reset":"true"}}', "expected": shown}
    endpoint = "/api/settings?host=host" if remote else "/api/settings"
    response = await app.test_client().post(endpoint, json=payload)
    assert response.status_code == (400 if remote else 409)
    assert "保存値が他で変更" in (await response.get_json())["error"]
    assert settings_routes.config_settings.load_config()[key] == "{}"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["temporary", "temporary-value"])
@pytest.mark.parametrize("latest", ["7", None])
async def test_temporary_save_is_refused_when_the_shown_value_was_changed_elsewhere(monkeypatch, action, latest):
    key = "codex_payg_weekly_budget_usd"
    usage = config_screen.config_usage
    fixed_responses.hosts(monkeypatch, ())
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    client = app.test_client()
    usage.update_temporary(key, latest, None)
    payload = {"action": action, "key": key, "value": "5"}
    response = await client.post("/api/settings", json={**payload, "expected": "5"})
    assert response.status_code == 409
    assert usage.temporary_settings() == ({key: latest} if latest else {})
    assert (await client.post("/api/settings", json=payload)).status_code == 200
    assert usage.temporary_settings() == {key: "5"}


@pytest.mark.parametrize("action", ["temporary", "temporary-value", "temporary-remove", "temporary-clear"])
def test_old_remote_cannot_ignore_temporary_preconditions(monkeypatch, action):
    key = "codex_payg_weekly_budget_usd"
    snapshot = {"settings": {key: {}}, "temporary": {"individual": True}}
    fixed_responses.snapshot(monkeypatch, snapshot)
    payload = (
        {"action": action, "expected_values": {key: "5"}}
        if action == "temporary-clear"
        else {"action": action, "key": key, "expected": "5"}
    )
    with pytest.raises(ValueError, match="SSH先のatkを更新"):
        settings_routes._remote_update("remote", payload)  # noqa: SLF001


@pytest.mark.parametrize("action", ["temporary-remove", "temporary-clear"])
@pytest.mark.parametrize("reserve", [False, True])
def test_removal_checks_deadline_even_when_the_value_matches(action, reserve):
    usage = config_screen.config_usage
    key = usage_settings.CLAUDE_RESERVE_KEY if reserve else "codex_payg_weekly_budget_usd"
    value = "off" if reserve else "5"
    if reserve:
        usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    current = "2099-01-01T00:00:00Z"
    usage.update_temporary(key, value, current)
    payload = {"action": action}
    if action == "temporary-clear":
        payload["expected_values"] = {key: value}
    else:
        payload.update(key=key, expected=value)
    deadline = "expected_reserve_until" if reserve else "expected_until"
    with pytest.raises(config_screen.SettingConflict, match="期限がほかで変更"):
        config_screen.update_settings({**payload, deadline: "2098-01-01T00:00:00Z"})
    assert usage.temporary_settings() == {key: value}
    config_screen.update_settings({**payload, deadline: current})
    assert not usage.temporary_settings()


@pytest.mark.asyncio
@pytest.mark.parametrize("reachable", [True, False])
async def test_budget_saved_on_another_host_is_read_again_after_syncing(monkeypatch, reachable):
    shared = {"remote": "10", "local": "10"}
    monkeypatch.setattr(config_access, "remote_hosts", lambda: ("peer",))
    monkeypatch.setattr(
        settings_routes, "_remote_update", lambda _host, payload, _expected: shared.update(remote=payload["value"])
    )
    monkeypatch.setattr(config_access, "remote_snapshot", lambda *_args, **_options: ({"settings": {}}, None))
    monkeypatch.setattr(config_screen, "settings_snapshot", lambda _home: {"settings": {"budget": shared["local"]}})

    synchronizing = asyncio.Event()

    async def synchronize():
        await synchronizing.wait()
        if not reachable:
            raise OSError("切断")
        shared["local"] = shared["remote"]

    async def read(_host):
        return {"budget": shared["local"]}

    app = quart.Quart(__name__)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080), synchronize)
    store = retained.for_app(app)
    del store.sources["catalog"]
    for kind in ("budget", "local-usage"):
        store.register(kind, read, 600)
    await app.startup()
    try:
        kinds = ("local-settings", "budget", "local-usage")
        await asyncio.gather(*(store.get(kind).ready.wait() for kind in kinds))
        finished = [store.get(kind).finished for kind in kinds]
        payload = {"action": "set", "key": "codex_payg_weekly_budget_usd", "value": "20"}
        assert (await app.test_client().post("/api/settings?host=peer", json=payload)).status_code == 200
        synchronizing.set()
        await asyncio.gather(*(event.wait() for event in finished))
        expected = "20" if reachable else "10"
        assert [store.get(kind).value for kind in kinds[1:]] == [{"budget": expected}] * 2
        local = store.get("local-settings").value
        assert local is not None and local["settings"] == {"budget": expected}
    finally:
        await app.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["temporary", "temporary-value", "temporary-remove", "temporary-clear"])
async def test_remote_temporary_conflict_rereads_the_destination_before_answering(monkeypatch, action):
    key = "codex_payg_weekly_budget_usd"
    snapshot = {"settings": {key: {}}, "temporary": {"individual": True, "checked_updates": True}}
    next_action = config_screen.temporary_conflict_action(action)
    reads = []

    def refuse(host, operation, payload):
        assert host == "peer" and payload["action"] == action
        return subprocess.CompletedProcess(operation, 2, b"", f"失敗: 競合\n次の操作: {next_action}".encode())

    async def reread(kind, host):
        reads.append((kind, host))

    fixed_responses.hosts(monkeypatch, ("peer",))
    monkeypatch.setattr(config_access, "remote_snapshot", lambda _host: (snapshot, refuse))
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    monkeypatch.setattr(retained.for_app(app), "reread", reread)
    payload = (
        {"action": action, "expected_values": {key: "5"}}
        if action == "temporary-clear"
        else {"action": action, "key": key, "expected": "5"}
    )
    response = await app.test_client().post("/api/settings?host=peer", json=payload)
    assert response.status_code == 409
    assert (await response.get_json())["next_action"] == next_action
    assert reads == [("settings", "peer")]
