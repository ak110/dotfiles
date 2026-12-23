"""「GLATasks連携」が、表示中の場所に依らず公開担当の場所のCLIだけを動かすこと。  pyfltr: allow-comment

実際の`atk`は起動しない。
"""

from __future__ import annotations

import pathlib
import subprocess
import typing

import pytest
import quart

from agent_toolkit._atk import publisher
from agent_toolkit._atk.serve import process_loop_drain, process_loop_glatasks, process_loop_remote
from agent_toolkit._testing.serve_sessions_support import _context, _load_remote_helper

_URL = "/api/process-loop/glatasks"
_HERE = publisher.Publisher("here", "eco", "Linux")
_FAR = publisher.Publisher("far", "aki", "Linux")


class _Cli:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[list[str]] = []
        self.error = ""
        self.hangs = False
        monkeypatch.setattr(process_loop_drain, "run_with_timeout", self._run)

    def _run(self, command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(command[-3:])
        if self.hangs:
            raise subprocess.TimeoutExpired(command, 50)
        return subprocess.CompletedProcess(command, 2 if self.error else 0, "成功: 始めた\n", self.error)


@pytest.fixture(name="cli")
def _cli(monkeypatch: pytest.MonkeyPatch) -> _Cli:
    monkeypatch.setattr(publisher, "here", lambda: _HERE)
    return _Cli(monkeypatch)


def _client(context: typing.Any) -> typing.Any:
    app = quart.Quart(__name__)
    process_loop_glatasks.register(app, context)
    return app.test_client()


def _peer(context: typing.Any, host: str, name: str, system: str | None, *, running: bool = True) -> list[str]:
    ops: list[str] = []
    helper = _load_remote_helper()

    class _Peer:
        def is_connected(self) -> bool:
            return True

        async def request(self, op: str, args: dict[str, typing.Any] | None = None) -> dict[str, typing.Any]:
            ops.append(op)
            if op == process_loop_remote.RUNNING:
                return {"ok": True, "running": running, "place": name, "system": system}
            return helper._handle_request({"id": 1, "op": op, **(args or {})})

    context.state.clients[host] = _Peer()
    return ops


@pytest.mark.asyncio
async def test_the_publishing_place_here_runs_its_own_cli(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, cli: _Cli
) -> None:
    monkeypatch.setattr(publisher, "registered", lambda: [_HERE, _FAR])
    client = _client(_context(tmp_path))

    response = await client.post(_URL, json={})
    assert response.status_code == 200 and (await response.get_json()) == {"message": "始めた"}
    assert cli.calls == [["wi", "process-loop", "glatasks"]]

    cli.error = "失敗: 終了待ちのため受け付けない\n次の操作: 受け付けを再開する"
    refused = await client.post(_URL, json={})
    assert refused.status_code == 409
    assert (await refused.get_json())["error"] == "終了待ちのため受け付けない。受け付けを再開する"

    cli.hangs = True
    hung = await client.post(_URL, json={})
    assert hung.status_code == 409 and "打ち切りました" in (await hung.get_json())["error"]


@pytest.mark.asyncio
async def test_another_publishing_place_is_operated_by_its_helper(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, cli: _Cli
) -> None:
    """同じ名前を名乗る別のOSの場所と、公開担当でない場所は動かさない。  pyfltr: allow-comment"""
    monkeypatch.setattr(publisher, "registered", lambda: [_FAR])
    context = _context(tmp_path, remote_hosts=["other", "windows", "wsl"])
    skipped = [_peer(context, "other", "ms@other", "Linux"), _peer(context, "windows", "aki@far", "Windows")]
    ops = _peer(context, "wsl", "aki@far", "Linux")
    client = _client(context)

    response = await client.post(_URL, json={})
    assert response.status_code == 200, await response.get_data()
    assert ops == [process_loop_remote.RUNNING, process_loop_glatasks.OP] and len(cli.calls) == 1
    assert skipped == [[process_loop_remote.RUNNING]] * 2

    cli.error = "失敗: 未連携"
    refused = await client.post(_URL, json={})
    assert refused.status_code == 409 and (await refused.get_json())["error"] == "未連携"


@pytest.mark.asyncio
async def test_an_unreachable_publishing_place_and_foreign_requests_start_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, cli: _Cli
) -> None:
    monkeypatch.setattr(publisher, "registered", lambda: [_FAR])
    context = _context(tmp_path, remote_hosts=["far"])
    client = _client(context)
    disconnected = await client.post(_URL, json={})
    _peer(context, "far", "aki@far", "Linux", running=False)
    stopped = await client.post(_URL, json={})
    for response in (disconnected, stopped):
        assert response.status_code == 409 and "公開担当の場所（aki@far (Linux)）" in (await response.get_json())["error"]
    cross_site = await client.post(_URL, json={}, headers={"Sec-Fetch-Site": "cross-site"})
    form = await client.post(_URL, form={})
    assert [cross_site.status_code, form.status_code] == [403, 400] and cli.calls == []
