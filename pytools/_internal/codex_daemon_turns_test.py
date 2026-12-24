import collections.abc
import contextlib
import typing

import pytest

from pytools._internal import codex_daemon_turns


class _Daemon:
    def __init__(self, pages: list[tuple[list[str], str | None]], states: dict[str, str]) -> None:
        self.pages = {None if index == 0 else pages[index - 1][1]: page for index, page in enumerate(pages)}
        self.states = states
        self.replies: list[dict[str, typing.Any]] = []

    async def send(self, value: dict[str, typing.Any]) -> None:
        if "id" not in value:
            return
        method, params = value["method"], value["params"]
        result: dict[str, typing.Any] = {}
        if method == "thread/loaded/list":
            data, cursor = self.pages[params.get("cursor")]
            result = {"data": data, "nextCursor": cursor}
        elif method == "thread/read":
            state = self.states[params["threadId"]]
            if state == "error":
                self.replies.append({"id": value["id"], "error": {"message": "thread not found"}})
                return
            result = {"thread": {"status": {"type": state}}}
        self.replies += [{"method": "thread/status/changed", "params": {}}, {"id": value["id"], "result": result}]

    async def receive(self) -> dict[str, typing.Any]:
        return self.replies.pop(0)


def _install(monkeypatch: pytest.MonkeyPatch, daemon: _Daemon) -> None:
    @contextlib.asynccontextmanager
    async def proxy(*_args: object, **_kwargs: object) -> collections.abc.AsyncGenerator[_Daemon]:
        yield daemon

    monkeypatch.setattr(codex_daemon_turns.codex_runtime, "find_runtime_launcher", lambda *, windows: "codex")
    monkeypatch.setattr(codex_daemon_turns.codex_transport, "native_proxy", proxy)


def test_reads_every_page_and_reports_only_unsettled_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    states = {"a": "idle", "b": "notLoaded", "c": "active", "d": "systemError"}
    _install(monkeypatch, _Daemon([(["a", "b"], "next"), (["c", "d"], None)], states))
    assert codex_daemon_turns.unsettled_threads() == ("c（active）", "d（systemError）")


def test_settled_threads_are_not_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Daemon([(["a", "b"], None)], {"a": "idle", "b": "notLoaded"}))
    assert codex_daemon_turns.unsettled_threads() == ()


def test_unreadable_thread_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Daemon([(["a"], None)], {"a": "error"}))
    with pytest.raises(codex_daemon_turns.QueryError, match="thread not found"):
        codex_daemon_turns.unsettled_threads()


def test_unreachable_daemon_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextlib.asynccontextmanager
    async def proxy(*_args: object, **_kwargs: object) -> collections.abc.AsyncGenerator[None]:
        raise ConnectionError("接続できない")
        yield

    monkeypatch.setattr(codex_daemon_turns.codex_runtime, "find_runtime_launcher", lambda *, windows: "codex")
    monkeypatch.setattr(codex_daemon_turns.codex_transport, "native_proxy", proxy)
    with pytest.raises(codex_daemon_turns.QueryError, match="接続できない"):
        codex_daemon_turns.unsettled_threads()
