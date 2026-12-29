import base64
import json
import pathlib
import types
import typing

import pytest

from agent_toolkit._atk.serve import sessions, sessions_models
from agent_toolkit._testing.serve_sessions_support import _context, _load_remote_helper


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_search_reads_large_records_to_the_end(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, remote: bool
) -> None:
    helper = _load_remote_helper()
    monkeypatch.setenv("HOME", str(tmp_path / "remote-home"))
    home = tmp_path / ("remote-home/.claude" if remote else "claude")
    path = home / "projects" / "repo" / "11111111-2222-3333-4444-555555555555.jsonl"
    path.parent.mkdir(parents=True)
    head, tail = (
        json.dumps({"type": "user", "timestamp": "2026-09-01T00:00:00Z", "cwd": "/r", "message": {"content": text}}).encode()
        for text in ("冒頭の語", "末尾の語")
    )
    with path.open("wb") as stream:
        stream.write(head + b"\n")
        stream.seek(65 * 1024 * 1024)
        stream.write(b"\n" + tail + b"\n")

    async def runner(_host: str, op: str, args: list[str]) -> str:
        return json.dumps(helper._list_payload() if op == "list" else helper._search_payload(*args[:1]))

    context = _context(tmp_path, remote_hosts=["peer"] if remote else [], ssh_runner=runner)
    for query, found in (("冒頭の語", [str(path)]), ("末尾の語", [str(path)]), ("無い語", [])):
        result, unavailable, retry = await sessions.search_sessions(context, query)
        assert [entry.path for entry in result] == found
        assert not unavailable and not retry


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_search_retries_only_timed_out_records_and_keeps_other_matches(tmp_path, monkeypatch, remote):
    helper = _load_remote_helper()
    host = "peer" if remote else "local-host"
    paths = [str(tmp_path / f"{name}.jsonl") for name in ("denied", "good", "slow")]
    entries = [
        helper.sessions_models.SessionSummary("claude", host, None, "message", str(index), path, None, None, None)
        for index, path in enumerate(paths)
    ]
    calls = []
    recovered = False

    def matches(path, *_args, **_kwargs):
        calls.append(path.stem)
        if path.stem == "denied":
            raise PermissionError
        if path.stem == "slow" and not recovered:
            raise TimeoutError
        return True

    async def listing(_context):
        return entries, []

    async def runner(_host, op, args):
        assert op == "search"
        return json.dumps(helper._search_payload(args[0], paths_b64=args[1] if len(args) > 1 else ""))

    monkeypatch.setattr(sessions, "list_sessions", listing)
    monkeypatch.setattr(sessions, "is_local_record_path", lambda *_args: True)
    monkeypatch.setattr(sessions, "record_matches", matches)
    monkeypatch.setattr(helper.sessions_models, "record_matches", matches)
    monkeypatch.setattr(helper, "_is_safe_record_path", lambda _path: True)
    monkeypatch.setattr(helper, "_list_payload", lambda *_args: {"entries": [entry.to_json() for entry in entries]})
    context = _context(tmp_path, remote_hosts=[host] if remote else [], ssh_runner=runner)

    result, unavailable, retry = await sessions.search_sessions(context, "match")
    assert [entry.path for entry in result] == [paths[1]]
    assert unavailable == [host]
    assert retry == {host: [paths[2]]}
    assert calls == ["denied", "good", "slow"]
    calls.clear()
    recovered = True
    result, unavailable, retry = await sessions.search_sessions(context, "match", retry)
    assert [entry.path for entry in result] == [paths[2]]
    assert not unavailable and not retry
    assert calls == ["slow"]


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_search_returns_unread_records_before_the_caller_gives_up(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, remote: bool
) -> None:
    helper = _load_remote_helper()
    now = started = 0.0
    paths = [f"/{index}.jsonl" for index in range(10)]
    entries = [
        helper.sessions_models.SessionSummary("claude", "local-host", None, "m", path, path, None, None, None) for path in paths
    ]

    def matches(path: pathlib.Path, *_args: typing.Any, deadline: float) -> bool:
        nonlocal now
        if now >= deadline:
            raise TimeoutError
        now += 5
        return path.name == "0.jsonl"

    monkeypatch.setattr(sessions_models.time, "monotonic", lambda: now)
    monkeypatch.setattr(sessions, "is_local_record_path", lambda *_args: True)
    monkeypatch.setattr(sessions, "record_matches", matches)
    monkeypatch.setattr(helper.sessions_models, "record_matches", matches)
    monkeypatch.setattr(helper, "_is_safe_record_path", lambda _path: True)
    monkeypatch.setattr(helper, "_list_payload", lambda *_args: {"entries": [entry.to_json() for entry in entries]})
    if remote:
        payload = helper._search_payload(base64.b64encode(b"query").decode())
        found, retry = payload["paths"], payload["retry_paths"]
    else:
        matched, _unavailable, retry = sessions._search_local(_context(tmp_path), entries, "query")
        found = list(matched)
    assert found == paths[:1] and retry and retry == paths[-len(retry) :]
    assert now - started < sessions_models.OPERATION_TIMEOUT_SEC["search"]


@pytest.mark.asyncio
async def test_remote_search_returns_the_rest_before_the_screen_gives_up(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    paths = [f"/{index:03}-{'x' * 200}.jsonl" for index in range(100)]
    entries = [sessions.SessionSummary("claude", "peer", None, "m", path, path, None, None, None) for path in paths]
    searched: list[str] = []

    async def listing(_context: sessions.SessionsContext) -> tuple[list[sessions.SessionSummary], list[dict[str, str]]]:
        return entries, []

    async def call(_context: sessions.SessionsContext, _host: str, _op: str, args: dict[str, str]) -> dict[str, typing.Any]:
        nonlocal now
        now += sessions_models.SEARCH_SCAN_SEC / 4
        batch = json.loads(base64.b64decode(args["paths"]))
        searched.extend(batch)
        return {"paths": batch, "retry_paths": []}

    monkeypatch.setattr(sessions, "time", types.SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(sessions, "list_sessions", listing)
    monkeypatch.setattr(sessions, "_remote_call", call)
    context = _context(tmp_path, remote_hosts=["peer"])
    retry: sessions.SearchTargets = {"peer": paths}
    found: list[str] = []
    while retry:
        began = now
        result, unavailable, retry = await sessions.search_sessions(context, "query", retry)
        assert result and not unavailable and now - began < 45
        found += [entry.path for entry in result]
    assert found == searched == paths


@pytest.mark.asyncio
@pytest.mark.parametrize("retrying", [False, True])
@pytest.mark.parametrize(("failure", "retryable"), [(TimeoutError, True), (PermissionError, False)])
async def test_search_skips_a_host_whose_list_could_not_be_read(
    tmp_path: pathlib.Path, failure: type[Exception], retryable: bool, retrying: bool
) -> None:
    path = "/remote/known.jsonl"
    failing = False
    ops: list[str] = []

    async def runner(_host: str, op: str, _args: list[str]) -> str:
        ops.append(op)
        if op == "search":
            return json.dumps({"paths": [path], "retry_paths": []})
        if failing:
            raise failure
        return json.dumps({"entries": [{"engine": "claude", "session_id": "known", "path": path}]})

    context = _context(tmp_path, remote_hosts=["peer"], ssh_runner=runner)
    await sessions.list_sessions(context)
    failing = True
    ops.clear()
    targets: sessions.SearchTargets | None = {"peer": [path]} if retrying else None

    found, unavailable, retry = await sessions.search_sessions(context, "query", targets)

    assert ops == ["list"]
    assert not found
    assert unavailable == ([] if retryable else ["peer"])
    assert retry == ({"peer": [path] if retrying else None} if retryable else {})
