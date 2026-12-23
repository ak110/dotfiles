"""process-loop画面の終了待ちの操作が、押した時の場所のCLIだけを動かすこと。実際の`atk`は起動しない。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import typing

import pytest
import quart

from agent_toolkit._atk.serve import process_loop_drain, process_loop_remote, retained
from agent_toolkit._common import delegated_session
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing.serve_sessions_support import _context, _load_remote_helper

_URL = "/api/process-loop/drain"


def _supervisor(root: pathlib.Path, *, running: bool) -> pathlib.Path:
    directory = root / "supervisor"
    directory.mkdir(parents=True)
    (directory / "state.json").write_text(json.dumps({"orchestrators": []}), encoding="utf-8")
    if running:
        identity = ProcessIdentity.of(os.getpid())
        assert identity is not None
        (directory / "runner.json").write_text(
            json.dumps({"pid": os.getpid(), "process": identity.payload()}), encoding="utf-8"
        )
    return directory


class _Cli:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, code: int = 0, error: str = "") -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.code, self.error = code, error
        monkeypatch.setattr(process_loop_drain, "run_with_timeout", self._run)

    def _run(self, command: list[str], *, env: dict[str, str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append((command[-4:], env))
        return subprocess.CompletedProcess(command, self.code, "" if self.code else "成功: 終えた\n", self.error)


def _client(context: typing.Any, directory: pathlib.Path) -> tuple[typing.Any, list[tuple[str, str | None]]]:
    app = quart.Quart(__name__)
    process_loop_drain.register(app, context, directory=lambda: directory)
    refreshed: list[tuple[str, str | None]] = []
    retained.for_app(app).request = lambda kind, host="", **_kwargs: refreshed.append((kind, host))  # type: ignore[method-assign]
    return app.test_client(), refreshed


def _peer(context: typing.Any, answer: typing.Callable[[str, dict[str, typing.Any]], dict[str, typing.Any]]) -> list[str]:
    ops: list[str] = []

    class _Peer:
        def is_connected(self) -> bool:
            return True

        async def request(self, op: str, args: dict[str, typing.Any] | None = None) -> dict[str, typing.Any]:
            ops.append(op)
            return {"ok": True, "running": True} if op == process_loop_remote.RUNNING else answer(op, args or {})

    context.state.clients["busy"] = _Peer()
    return ops


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "option"), [("drain", "--drain"), ("resume", "--resume")])
async def test_local_place_runs_the_cli_as_the_user(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, action: str, option: str
) -> None:
    markers = (*delegated_session.CURRENT_CONVERSATION_ENVS, delegated_session.OWNER_SESSION_ENV)
    for name in markers:
        monkeypatch.setenv(name, "orchestrator")
    cli = _Cli(monkeypatch)
    client, refreshed = _client(_context(tmp_path), _supervisor(tmp_path, running=True))

    response = await client.post(_URL, json={"place": "", "action": action})

    assert response.status_code == 200 and (await response.get_json())["message"] == "成功: 終えた"
    ((command, env),) = cli.calls
    assert command == ["wi", "process-loop", "stop", option]
    assert not env.keys() & set(markers), "serveを起動した会話の印で、担当の操作として拒ませない"
    assert refreshed == [("loop-status", "")]


@pytest.mark.asyncio
async def test_remote_place_is_operated_by_its_own_helper(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = _Cli(monkeypatch)
    helper = _load_remote_helper()
    context = _context(tmp_path, remote_hosts=["busy"])
    ops = _peer(context, lambda op, args: helper._handle_request({"id": 1, "op": op, **args}))
    client, refreshed = _client(context, _supervisor(tmp_path, running=True))

    response = await client.post(_URL, json={"place": "busy", "action": "drain"})

    assert response.status_code == 200, await response.get_data()
    assert ops == [process_loop_remote.RUNNING, process_loop_drain.OP]
    assert len(cli.calls) == 1 and refreshed == [("loop-status", "busy")]

    cli.code, cli.error = 2, "失敗: 止まっているため、終了待ちにしなかった"
    refused = await client.post(_URL, json={"place": "busy", "action": "drain"})
    assert refused.status_code == 409 and "止まっているため" in (await refused.get_json())["error"]


@pytest.mark.asyncio
async def test_place_with_an_old_version_is_reported_as_needing_an_update(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Cli(monkeypatch)
    context = _context(tmp_path, remote_hosts=["busy"])
    _peer(context, lambda op, _args: {"ok": False, "error": f"unknown op: {op}"})
    client, refreshed = _client(context, _supervisor(tmp_path, running=False))

    response = await client.post(_URL, json={"place": "busy", "action": "drain"})

    assert response.status_code == 409 and "この場所の更新が要ります" in (await response.get_json())["error"]
    assert refreshed == []


@pytest.mark.asyncio
async def test_stopped_place_and_rejected_requests_operate_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _Cli(monkeypatch)
    context = _context(tmp_path, remote_hosts=["busy"])
    ops = _peer(context, lambda _op, _args: pytest.fail("別の場所を操作した"))
    client, _ = _client(context, _supervisor(tmp_path, running=False))
    body = {"place": "", "action": "drain"}

    stopped = await client.post(_URL, json=body)
    cross_site = await client.post(_URL, json=body, headers={"Sec-Fetch-Site": "cross-site"})
    form = await client.post(_URL, form=body)
    unknown = await client.post(_URL, json={"place": "busy", "action": "stop"})
    missing = await client.post(_URL, json={"action": "drain"})

    assert [r.status_code for r in (stopped, cross_site, form, unknown, missing)] == [409, 403, 400, 400, 400]
    assert cli.calls == [] and set(ops) == {process_loop_remote.RUNNING}
