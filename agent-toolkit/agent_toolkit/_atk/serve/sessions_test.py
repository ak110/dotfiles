import asyncio
import base64
import json
import pathlib
import types
import typing

import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import sessions, sessions_models, state
from agent_toolkit._atk.ssh import remote as _atk_serve_remote
from agent_toolkit._testing import serve_remote_support
from agent_toolkit._testing.serve_sessions_support import (
    _claude_record,
    _connected_client,
    _context,
    _FakeRpcClient,
    _runner_returning,
)
from agent_toolkit._testing.serve_support import _failed_ssh


@pytest.mark.asyncio
async def test_session_stream_restores_long_rpc_response_and_notifications(tmp_path: pathlib.Path) -> None:
    context = _context(tmp_path, remote_hosts=["remote-host"])
    client = sessions.RemoteSessionClient("remote-host", context.state)
    queue = await sessions.subscribe(context.state)
    future = asyncio.get_running_loop().create_future()
    client._pending[1] = future
    response = {"type": "response", "id": 1, "ok": True, "data": "あ" * 50000}
    stream = asyncio.StreamReader(limit=64)
    stream.feed_data(
        (
            json.dumps({"type": "ready"})
            + "\n"
            + json.dumps({"type": "refresh"})
            + "\n"
            + json.dumps(response, ensure_ascii=False)
        ).encode()
    )
    stream.feed_eof()

    await client._read_events(stream)

    assert context.state.host_status["remote-host"] == "connected"
    assert json.loads(queue.get_nowait()) == {"type": "refresh"}
    assert future.result() == response


@pytest.mark.asyncio
async def test_unconfirmed_helper_stop_blocks_reconnect_until_same_process_stops(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path, remote_hosts=["remote-host"])
    client = sessions.RemoteSessionClient("remote-host", context.state)
    client._backoff = 0
    helper = types.SimpleNamespace(stdout=asyncio.StreamReader(), stdin=None, returncode=None, pid=99)
    helper.stdout.feed_eof()
    events: list[tuple[str, object]] = []
    results = iter([False, False, True])

    async def connect() -> object:
        events.append(("connect", None))
        if len([event for event in events if event[0] == "connect"]) > 1:
            raise asyncio.CancelledError
        return helper

    async def stop(proc: object, _stderr_task: object) -> bool:
        events.append(("stop", proc))
        return next(results, True)

    monkeypatch.setattr(client, "_connect", connect)
    monkeypatch.setattr(_atk_serve_remote, "stop_resident_helper", stop)
    with pytest.raises(asyncio.CancelledError):
        await client.run()

    assert events == [
        ("connect", None),
        ("stop", helper),
        ("stop", helper),
        ("stop", helper),
        ("connect", None),
        ("stop", None),
    ]


@pytest.mark.asyncio
async def test_unreachable_host_is_logged_once_until_it_connects_or_the_reason_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = sessions.RemoteSessionClient("peer", _context(tmp_path, remote_hosts=["peer"]).state)
    ready = types.SimpleNamespace(stdout=asyncio.StreamReader(), stdin=None, returncode=0)
    ready.stdout.feed_data(b'{"type": "ready"}\n')
    ready.stdout.feed_eof()
    outcomes = [*[OSError("時間切れ")] * 5, OSError("拒否"), ready, OSError("時間切れ")]

    async def connect() -> object:
        if not outcomes:
            raise asyncio.CancelledError
        if isinstance(outcome := outcomes.pop(0), Exception):
            raise outcome
        return outcome

    async def no_wait() -> None:
        return None

    monkeypatch.setattr(client, "_connect", connect)
    monkeypatch.setattr(client, "_wait_before_reconnect", no_wait)
    caplog.set_level("INFO")
    with pytest.raises(asyncio.CancelledError):
        await client.run()
    rows = [(record.levelname, record.getMessage().rpartition(": ")[2]) for record in caplog.records]
    assert rows[:3] == [("INFO", "時間切れ"), ("WARNING", "時間切れ"), ("WARNING", "拒否")]
    assert [reason for _level, reason in rows[3:]] == ["時間切れ"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/home/aki/.claude/projects/p/a.jsonl", True),
        ("/home/aki/.claude/projects/../../etc/a.jsonl", False),
        ("/home/aki/.claude/projects/p/a.txt", False),
        ("", False),
        ("C:\\Users\\aki\\a.jsonl", True),
        ("C:\\Users\\aki\\..\\outside.jsonl", False),
        ("C:\\Users\\aki\\a.txt", False),
        ("relative\\a.jsonl", False),
    ],
)
def test_remote_record_path_is_validated_before_ssh(raw: str, expected: bool) -> None:
    assert sessions.is_safe_remote_record_path(raw) is expected


@pytest.mark.asyncio
async def test_half_of_a_cut_emoji_in_one_record_keeps_the_list_readable(tmp_path: pathlib.Path) -> None:
    record = _claude_record(tmp_path)
    text = record.read_text(encoding="utf-8")
    record.write_text(text.replace(json.dumps("やあ", ensure_ascii=False), '"やあ\\ud83d"'), encoding="utf-8")
    context = _context(tmp_path, state_dir=tmp_path / "state")
    app = serve_app.create_app(
        tmp_path / "notes", config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path), sessions_context=context
    )

    response = await app.test_client().get("/api/sessions/list")

    assert response.status_code == 200
    assert "やあ\ufffd" in await response.get_data(as_text=True)
    assert (tmp_path / "state" / "serve" / "session-list.json").is_file()


@pytest.mark.asyncio
async def test_remote_entries_are_merged_into_the_listing(tmp_path: pathlib.Path) -> None:
    _claude_record(tmp_path)
    runner, calls = _runner_returning(
        {
            "ok": True,
            "entries": [
                {
                    "engine": "codex",
                    "cwd": "/srv/work",
                    "first_user_message": "リモートの最初の発話",
                    "session_id": "remote-session",
                    "path": "/home/aki/.codex/sessions/2026/09/01/rollout-x.jsonl",
                    "started_at": "2026-09-02T00:00:00Z",
                    "updated_at": 1_800_000_000,
                    "size": 12,
                }
            ],
        }
    )
    context = _context(tmp_path, remote_hosts=["remote-host"], ssh_runner=runner)

    entries, warnings = await sessions.list_sessions(context)

    assert warnings == []
    assert [entry.session_id for entry in entries] == [
        "remote-session",
        "11111111-2222-3333-4444-555555555555",
    ]
    assert {(entry.host, entry.session_id) for entry in entries} == {
        ("local-host", "11111111-2222-3333-4444-555555555555"),
        ("remote-host", "remote-session"),
    }
    remote = next(entry for entry in entries if entry.host == "remote-host")
    assert remote.cwd == "/srv/work"
    assert remote.first_user_message == "リモートの最初の発話"
    assert remote.started_at == "2026-09-02T00:00:00Z"
    assert calls == [("remote-host", "list", [])]


@pytest.mark.asyncio
async def test_unreachable_host_is_reported_and_others_are_returned(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    _claude_record(tmp_path)

    async def runner(host: str, op: str, args: list[str]) -> str:
        del op, args
        if host == "down-host":
            raise OSError("接続できません")
        return json.dumps({"ok": True, "entries": []})

    context = _context(tmp_path, remote_hosts=["down-host", "up-host"], ssh_runner=runner)

    entries, warnings = await sessions.list_sessions(context)

    assert [entry.host for entry in entries] == ["local-host"]
    assert [warning["host"] for warning in warnings] == ["down-host"]
    assert warnings[0]["reason"].startswith("記録を取得できません: ")
    assert "接続できません" not in warnings[0]["reason"]
    assert "接続できません" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (b"helper not found\n", "helper not found"),
        (b"  \n ", "標準エラー出力はありません"),
        (b"\xff\xfe helper failed", "helper failed"),
    ],
    ids=["message", "empty", "undecodable"],
)
async def test_remote_failure_logs_stderr_without_exposing_reason(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    stderr: bytes,
    expected: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(_atk_serve_remote, "run_ssh", _failed_ssh(2, stderr))
    context = _context(tmp_path, remote_hosts=["down-host"])

    _, warnings = await sessions.list_sessions(context)

    reason = warnings[0]["reason"]
    assert reason.startswith("記録を取得できません: ")
    assert "「atk serve」のログに原因" in reason
    assert expected not in reason
    assert "RemoteHelperError:" in caplog.text and "終了コード2" in caplog.text and expected in caplog.text


@pytest.mark.asyncio
async def test_long_stderr_keeps_the_tail_in_the_log(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    head = "先頭の行" * sessions.STDERR_EXCERPT_MAX_CHARS
    stderr = f"{head}\n末尾の理由\n".encode()
    monkeypatch.setattr(_atk_serve_remote, "run_ssh", _failed_ssh(2, stderr))
    context = _context(tmp_path, remote_hosts=["down-host"])

    _, warnings = await sessions.list_sessions(context)

    reason = warnings[0]["reason"]
    assert "末尾の理由" not in reason
    assert "末尾の理由" in caplog.text
    assert head not in caplog.text and len(caplog.text) < len(head)


@pytest.mark.asyncio
async def test_host_status_reports_connection_state(tmp_path: pathlib.Path) -> None:
    context = _context(tmp_path, remote_hosts=["remote-host"])

    assert await sessions.host_status(context) == {"local-host": "connected", "remote-host": "connecting"}

    async with context.state.lock:
        context.state.host_status["remote-host"] = "disconnected"
    assert (await sessions.host_status(context))["remote-host"] == "disconnected"


@pytest.mark.asyncio
async def test_remote_call_falls_back_to_single_ssh(tmp_path: pathlib.Path) -> None:
    runner, calls = _runner_returning({"ok": True, "entries": []})
    context = _context(tmp_path, remote_hosts=["remote-host"], ssh_runner=runner)

    disconnected = _FakeRpcClient(connected=False, response={"ok": True, "entries": []})
    context.state.clients["remote-host"] = typing.cast(typing.Any, disconnected)
    assert await sessions._remote_call(context, "remote-host", "list", {}) == {"ok": True, "entries": []}
    context.state.clients["remote-host"] = typing.cast(
        typing.Any, _FakeRpcClient(connected=True, response=RuntimeError("切断"))
    )
    assert await sessions._remote_call(context, "remote-host", "list", {}) == {"ok": True, "entries": []}

    failing = _FakeRpcClient(connected=True, response={"ok": False, "error": "no such file"})
    context.state.clients["remote-host"] = typing.cast(typing.Any, failing)
    assert await sessions._remote_call(context, "remote-host", "list", {}) == {"ok": True, "entries": []}

    assert calls == [("remote-host", "list", []), ("remote-host", "list", []), ("remote-host", "list", [])]
    assert failing.calls == [("list", {})]


@pytest.mark.asyncio
async def test_remote_list_accepts_response_slower_than_read_timeout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sessions.OPERATION_TIMEOUT_SEC, "read", 0.05)
    monkeypatch.setitem(sessions.OPERATION_TIMEOUT_SEC, "list", 5.0)
    runner, calls = _runner_returning({"ok": True, "entries": []})
    context = _context(tmp_path, remote_hosts=["remote-host"], ssh_runner=runner)
    client, stdin = _connected_client(context, "remote-host")

    async def respond_late() -> None:
        while not stdin.requests:
            await asyncio.sleep(0.01)
        stream = asyncio.StreamReader()
        response = {
            "type": "response",
            "id": stdin.requests[0]["id"],
            "ok": True,
            "entries": [{"engine": "claude", "path": "/r/a.jsonl"}],
        }
        stream.feed_data(json.dumps(response).encode("utf-8") + b"\n")
        stream.feed_eof()
        loop = asyncio.get_running_loop()
        after_read_deadline = loop.time() + 0.2
        with monkeypatch.context() as clock_patch:
            clock_patch.setattr(loop, "time", lambda: after_read_deadline)
            advanced = asyncio.Event()
            loop.call_later(0, advanced.set)
            await advanced.wait()
            await client._read_events(stream)

    responder = asyncio.ensure_future(respond_late())
    entries, warnings = await sessions.list_sessions(context)
    await responder

    assert [(entry.host, entry.path) for entry in entries] == [("remote-host", "/r/a.jsonl")]
    assert not warnings
    assert not calls
    assert [request["op"] for request in stdin.requests] == ["list"]


@pytest.mark.asyncio
async def test_remote_list_rpc_timeout_does_not_fall_back(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sessions.OPERATION_TIMEOUT_SEC, "list", 0.05)
    runner, calls = _runner_returning({"ok": True, "entries": []})
    context = _context(tmp_path, remote_hosts=["remote-host"], ssh_runner=runner)
    _connected_client(context, "remote-host")

    entries, warnings = await sessions.list_sessions(context)

    assert not [entry for entry in entries if entry.host == "remote-host"]
    assert not calls
    assert [warning["host"] for warning in warnings] == ["remote-host"]
    assert warnings[0]["retryable"] == "true"
    assert warnings[0]["reason"] == "記録を取得できません: 一時的に取得できません。"
    assert "上限の0.05秒" not in warnings[0]["reason"]


@pytest.mark.asyncio
async def test_remote_call_uses_rpc_when_connected(tmp_path: pathlib.Path) -> None:
    runner, calls = _runner_returning({"ok": True, "entries": []})
    context = _context(tmp_path, remote_hosts=["remote-host"], ssh_runner=runner)
    client = _FakeRpcClient(connected=True, response={"ok": True, "entries": [{"path": "/x.jsonl"}]})
    context.state.clients["remote-host"] = typing.cast(typing.Any, client)

    payload = await sessions._remote_call(context, "remote-host", "list", {})

    assert payload["entries"] == [{"path": "/x.jsonl"}]
    assert not calls
    assert client.calls == [("list", {})]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record_path", ["/home/aki/.claude/projects/p/abc.jsonl", "C:\\Users\\aki\\.claude\\projects\\p\\abc.jsonl"]
)
async def test_remote_detail_is_normalized_like_local(tmp_path: pathlib.Path, record_path: str) -> None:
    text = json.dumps({"type": "user", "timestamp": "2026-09-01T00:00:00Z", "message": {"content": "やあ"}}) + "\n"
    runner, calls = _runner_returning({"ok": True, "data": base64.b64encode(text.encode("utf-8")).decode("ascii")})
    context = _context(tmp_path, remote_hosts=["remote-host"], ssh_runner=runner)

    detail = await sessions.session_detail(context, "claude", "remote-host", record_path)

    assert detail["host"] == "remote-host"
    assert detail["session_id"] == "abc"
    assert detail["path"] == record_path
    assert [event["text"] for event in detail["events"]] == ["やあ"]
    assert calls[0][1] == "read"


@pytest.mark.asyncio
async def test_remote_subagents_are_listed_or_reported_as_unavailable(tmp_path: pathlib.Path) -> None:
    text = json.dumps({"type": "user", "timestamp": "2026-09-01T00:00:00Z", "message": {"content": "やあ"}}) + "\n"
    data = base64.b64encode(text.encode("utf-8")).decode("ascii")
    subagent = {
        "agent_id": "agent-1",
        "agent_type": "Explore",
        "description": "探索",
        "spawn_depth": 1,
        "parent_agent_id": None,
        "model": "opus",
        "path": "/home/aki/.claude/projects/p/abc/subagents/agent-1.jsonl",
    }

    async def detail_for(payload: dict[str, typing.Any]) -> dict[str, typing.Any]:
        runner, _ = _runner_returning(payload)
        context = _context(tmp_path, remote_hosts=["remote-host"], ssh_runner=runner)
        return await sessions.session_detail(context, "claude", "remote-host", "/home/aki/.claude/projects/p/abc.jsonl")

    listed = await detail_for({"ok": True, "data": data, "subagents": [subagent]})
    assert listed["subagents"] == [subagent]
    assert listed["subagents_unavailable"] is False

    legacy = await detail_for({"ok": True, "data": data})
    assert legacy["subagents"] is None
    assert legacy["subagents_unavailable"] is True

    empty = await detail_for({"ok": True, "data": data, "subagents": []})
    assert empty["subagents"] is None
    assert empty["subagents_unavailable"] is False


@pytest.mark.asyncio
async def test_unknown_engine_or_host_is_not_found(tmp_path: pathlib.Path) -> None:
    runner, _ = _runner_returning({"ok": True, "data": ""})
    context = _context(tmp_path, remote_hosts=["remote-host"], ssh_runner=runner)

    for engine, host, path in (
        ("gemini", "remote-host", "/a.jsonl"),
        ("claude", "unknown", "/a.jsonl"),
        ("claude", "remote-host", "/home/aki/../etc/a.jsonl"),
    ):
        with pytest.raises(sessions.SessionNotFoundError):
            await sessions.session_detail(context, engine, host, path)


def test_local_hostname_must_not_collide_with_remote_hosts(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError):
        _context(tmp_path, remote_hosts=["local-host"])


@pytest.mark.asyncio
async def test_remote_change_notifications_are_relayed_to_subscribers(tmp_path: pathlib.Path) -> None:
    context = _context(tmp_path, remote_hosts=["remote-host"])
    client = sessions.RemoteSessionClient("remote-host", context.state)
    queue = await sessions.subscribe(context.state)
    stream = asyncio.StreamReader()
    stream.feed_data(
        b'{"type":"ready","host":"remote-host"}\n{"type":"record","engine":"claude","path":"/r/a.jsonl"}\n{"type":"unknown"}\n'
    )
    stream.feed_eof()

    await client._read_events(stream)

    assert json.loads(queue.get_nowait()) == {"type": "refresh"}
    assert json.loads(queue.get_nowait()) == {
        "type": "record",
        "host": "remote-host",
        "engine": "claude",
        "path": "/r/a.jsonl",
    }
    assert queue.empty()
    stream = asyncio.StreamReader()
    stream.feed_data(b'{"type":"refresh"}\n')
    stream.feed_eof()
    await client._read_events(stream)
    assert json.loads(queue.get_nowait()) == {"type": "refresh"}


@pytest.mark.asyncio
async def test_run_does_not_reconnect_when_cancelled_during_cleanup(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[tuple[typing.Any, ...]] = []
    fake_exec = serve_remote_support.disconnecting_resident_ssh(tmp_path / "cleanup.release", started)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    context = _context(tmp_path, remote_hosts=["remote-host"])
    sessions.start_remote_clients(context)
    while context.state.host_status.get("remote-host") != "disconnected":
        await asyncio.sleep(0.01)

    while not (tmp_path / "cleanup.ready").exists():
        await asyncio.sleep(0.01)

    await sessions.stop_remote_clients(context)

    assert len(started) == 1


@pytest.mark.asyncio
async def test_remote_helper_failure_does_not_offer_ssh_as_normal_action(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_atk_serve_remote, "run_ssh", _failed_ssh(2, b"helper not found\n"))
    context = _context(tmp_path, remote_hosts=["down-host"])

    _, warnings = await sessions.list_sessions(context)

    warning = warnings[0]
    assert warning["retryable"] == "false"
    assert "次の操作:" not in warning["reason"]
    assert "ssh down-host" not in warning["reason"]


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"ok": True}, "delivered"),
        ({"next_action": "Codexには会話内modが無く、本文を表示できない。同じ本文を最終応答に書く"}, "unavailable"),
        ({"ok": False}, "rejected"),
        ({"next_action": "配置結果を確認できないため再送せず、必要な情報だけを通常の応答本文で伝える"}, "unknown"),
        (None, "unknown"),
    ],
)
def test_session_reports_use_exact_tool_names_and_correlate_results(engine, result, expected):
    payload = {
        "type": "function_call",
        "name": "mcp__agents_server__send_to_user",
        "call_id": "report-1",
        "arguments": json.dumps({"message": "**報告する本文**"}),
    }
    call = {"type": "response_item", "payload": payload}
    other = {**call, "payload": {**payload, "name": "foreign_send_to_user", "call_id": "not-report"}}
    result_record = {
        "type": "response_item",
        "payload": {"type": "function_call_output", "call_id": "report-1", "output": json.dumps(result, ensure_ascii=False)},
    }
    if engine == "claude":
        call = {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "report-1",
                        "name": "mcp__plugin_agent-toolkit_agents_server__send_to_user",
                        "input": {"message": "**報告する本文**"},
                    }
                ]
            },
        }
        other = {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": "not-report", "name": "foreign_send_to_user"}]},
        }
        result_record = {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "report-1",
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                ]
            },
        }
    records, broken = session_record_format.parse_records(
        "\n".join(["not-json", json.dumps(call), json.dumps(other), *([json.dumps(result_record)] if result else [])]),
        include_positions=True,
    )
    detail = sessions_models.build_detail(engine, records, broken_lines=broken, subagents=None, subagents_unavailable=False)
    report, unrelated, *responses = detail["events"]
    assert (report["kind"], report["text"], report["delivery_status"], report["line"], report["ordinal"]) == (
        "user_report",
        "**報告する本文**",
        expected,
        2,
        0,
    )
    assert unrelated["kind"] == "tool_call"
    assert [row["index"] for row in detail["conversation"]] == [0, 1]
    if responses:
        assert responses[0]["report_index"] == 0
        assert report["result_index"] == 2


def test_delegate_view_contains_only_request_and_last_assistant():
    messages = [
        ("user", "委譲元の依頼"),
        ("assistant", "中間の発話"),
        ("user", "委譲元の追送"),
        ("assistant", "最終の発話"),
    ]
    text = "\n".join(
        json.dumps({"type": role, "isSidechain": True, "message": {"role": role, "content": body}}) for role, body in messages
    )
    records, broken = session_record_format.parse_records(text, include_positions=True)
    detail = sessions_models.build_detail("claude", records, broken_lines=broken, subagents=None, subagents_unavailable=False)
    assert [(detail["events"][row["index"]]["line"], row["text"]) for row in detail["conversation"]] == [
        (1, "委譲元の依頼"),
        (4, "最終の発話"),
    ]


@pytest.mark.asyncio
async def test_connected_remote_list_reuses_only_unchanged_successes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, calls = _runner_returning({"ok": True, "entries": []})
    context = _context(tmp_path, remote_hosts=["away"], ssh_runner=runner)
    client, _ = _connected_client(context, "away")
    client.watching = True
    requests = []

    async def request(op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        requests.append(op)
        if len(requests) == 5:
            raise TimeoutError
        return {"ok": True, "entries": [{"path": f"/r/{len(requests)}.jsonl"}]}

    monkeypatch.setattr(client, "request", request)

    async def listed(number: int) -> None:
        entries, warnings = await sessions.list_sessions(context)
        assert not warnings
        assert [entry.path for entry in entries] == [f"/r/{number}.jsonl"]
        assert requests == ["list"] * number

    await listed(1)
    await sessions.deliver_refresh(context.state)
    await listed(1)
    for number, kind in enumerate(("refresh", "record", "ready"), start=2):
        stream = asyncio.StreamReader()
        stream.feed_data(
            json.dumps({"type": kind, "engine": "claude", "path": "/r/a.jsonl", "watching": True}).encode() + b"\n"
        )
        stream.feed_eof()
        await client._read_events(stream)
        await listed(number)
        await listed(number)
    context.state.remote_lists["away"].received_at -= sessions_models.LOCAL_LIST_REUSE_SEC
    _, warnings = await sessions.list_sessions(context)
    assert [warning["host"] for warning in warnings] == ["away"]
    await listed(6)
    stream = asyncio.StreamReader()
    stream.feed_data(b'{"type":"ready","watching":false}\n')
    stream.feed_eof()
    await client._read_events(stream)
    await listed(7)
    await listed(8)
    client._connected = False
    assert await sessions.list_sessions(context) == ([], [])
    assert len(calls) == 1
