import collections.abc
import concurrent.futures
import contextlib
import http.client
import http.server
import json
import pathlib
import threading

import pytest

from pytools.desktop_commander_mcp import _sessions, server

_TOKEN = "test-bearer"


class _Gateway(http.server.ThreadingHTTPServer):
    # supergatewayのセッションの扱い（初期化でIDを発行し、知らないIDへ404を返す）だけを再現する。  pyfltr: allow-comment
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _GatewayHandler)
        self.sessions: dict[str, list[str]] = {}
        self.initialize_params: list[dict[str, object]] = []
        self.accepts_initialize = True
        self.conflict_on_get = False
        self._issued = 0
        self._lock = threading.Lock()

    def open_session(self, params: dict[str, object]) -> str:
        with self._lock:
            self._issued += 1
            session = f"session-{self._issued}"
            self.sessions[session] = []
            self.initialize_params.append(params)
            return session

    def restart(self) -> None:
        self.sessions.clear()


class _GatewayHandler(http.server.BaseHTTPRequestHandler):
    @property
    def gateway(self) -> _Gateway:
        assert isinstance(self.server, _Gateway)
        return self.server

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 -- 基底クラスの引数名に合わせる。
        del format, args

    def do_GET(self) -> None:
        if self.headers.get("Mcp-Session-Id") in self.gateway.sessions and self.gateway.conflict_on_get:
            self._reply(409, {"error": "Only one SSE stream is allowed per session"})
            return
        self._known_session_only()

    def do_DELETE(self) -> None:
        session = self.headers.get("Mcp-Session-Id")
        if session in self.gateway.sessions:
            del self.gateway.sessions[session]
            self._reply(200, None)
        else:
            self._reply(404, "Session not found")

    def do_POST(self) -> None:
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        session = self.headers.get("Mcp-Session-Id")
        if session is None and message["method"] == "initialize":
            if not self.gateway.accepts_initialize:
                self._reply(500, {"error": "spawn failed"})
                return
            self._reply(
                200,
                {"id": message["id"], "result": {"serverInfo": {"name": "dc"}}},
                self.gateway.open_session(message["params"]),
            )
        elif session not in self.gateway.sessions:
            self._reply(404, {"error": {"code": -32001, "message": "Session not found"}})
        elif message["method"] == "unknown":
            self._reply(404, {"error": {"code": -32601, "message": "Method not found"}}, session)
        else:
            self.gateway.sessions[session].append(message["method"])
            if "id" in message:
                self._reply(200, {"id": message["id"], "result": "ok"}, session)
            else:
                self._reply(202, None, session)

    def _known_session_only(self) -> None:
        known = self.headers.get("Mcp-Session-Id") in self.gateway.sessions
        self._reply(200 if known else 404, None if known else "Session not found")

    def _reply(self, status: int, body: object, session: str | None = None) -> None:
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        if session is not None:
            self.send_header("mcp-session-id", session)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Client:
    def __init__(self, port: int) -> None:
        self._port = port

    def send(
        self, method: str, session: str | None, message: dict[str, object] | None = None, token: str = _TOKEN
    ) -> tuple[int, str | None, bytes]:
        headers = {"Authorization": f"Bearer {token}", "MCP-Protocol-Version": "2025-11-25"}
        if session is not None:
            headers["Mcp-Session-Id"] = session
        connection = http.client.HTTPConnection("127.0.0.1", self._port, timeout=10)
        with contextlib.closing(connection):
            connection.request(method, "/mcp", body=json.dumps(message).encode() if message else None, headers=headers)
            response = connection.getresponse()
            return response.status, response.getheader("Mcp-Session-Id"), response.read()

    def open(self) -> str:
        status, session, _ = self.send("POST", None, {"id": 0, "method": "initialize", "params": {}})
        assert status == 200
        assert session is not None
        return session

    def call(self, session: str, method: str = "tools/call") -> tuple[int, str | None, bytes]:
        return self.send("POST", session, {"id": 7, "method": method})


@contextlib.contextmanager
def _serving(target: http.server.ThreadingHTTPServer) -> collections.abc.Generator[None]:
    thread = threading.Thread(target=target.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield
    finally:
        target.shutdown()
        target.server_close()
        thread.join()


@pytest.fixture(name="gateway")
def _gateway() -> collections.abc.Iterator[_Gateway]:
    gateway = _Gateway()
    with _serving(gateway):
        yield gateway


@pytest.fixture(name="client")
def _client(gateway: _Gateway, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> collections.abc.Iterator[_Client]:
    bearer = tmp_path / "master_bearer"
    bearer.write_text(_TOKEN, encoding="utf-8")
    monkeypatch.setattr(server, "MASTER_BEARER_FILE", str(bearer))
    monkeypatch.setattr(server, "STORE_FILE", str(tmp_path / "store.json"))
    monkeypatch.setattr(server, "_upstream", _sessions.UpstreamSessions("127.0.0.1", gateway.server_port))
    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    proxy.daemon_threads = True
    with _serving(proxy):
        yield _Client(proxy.server_port)


def test_call_continues_with_same_id_after_each_gateway_restart(gateway: _Gateway, client: _Client) -> None:
    session = client.open()
    for _ in range(2):
        gateway.restart()
        status, returned, body = client.call(session)
        assert (status, returned) == (200, session)
        assert json.loads(body) == {"id": 7, "result": "ok"}
        assert client.call(session)[0] == 200
        assert list(gateway.sessions.values()) == [["notifications/initialized", "tools/call", "tools/call"]]
    assert [params.get("protocolVersion") for params in gateway.initialize_params] == [None, "2025-11-25", "2025-11-25"]


def test_concurrent_calls_share_one_renewed_session(gateway: _Gateway, client: _Client) -> None:
    session = client.open()
    gateway.restart()
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        results = list(pool.map(client.call, [session] * 4))
    assert [status for status, _, _ in results] == [200] * 4
    assert list(gateway.sessions.values()) == [["notifications/initialized", *["tools/call"] * 4]]


def test_get_and_delete_do_not_create_session_but_follow_renewed_one(gateway: _Gateway, client: _Client) -> None:
    session = client.open()
    gateway.restart()
    assert client.send("GET", session)[0] == 404
    assert client.send("DELETE", session)[0] == 404
    assert not gateway.sessions
    client.call(session)
    assert client.send("GET", session)[0] == 200


def test_unauthenticated_call_does_not_create_session(gateway: _Gateway, client: _Client) -> None:
    session = client.open()
    gateway.restart()
    assert client.send("POST", session, {"id": 7, "method": "tools/call"}, token="wrong")[0] == 401
    assert not gateway.sessions


def test_not_found_for_other_reason_is_returned_unchanged(gateway: _Gateway, client: _Client) -> None:
    status, _, body = client.call(client.open(), "unknown")
    assert status == 404
    assert json.loads(body)["error"]["message"] == "Method not found"
    assert len(gateway.initialize_params) == 1


def test_original_not_found_is_returned_when_renewal_fails(gateway: _Gateway, client: _Client) -> None:
    session = client.open()
    gateway.restart()
    gateway.accepts_initialize = False
    status, _, body = client.call(session)
    assert status == 404
    assert json.loads(body)["error"]["message"] == "Session not found"
    gateway.accepts_initialize = True
    assert client.call(session)[0] == 200


def test_multiple_clients_share_one_upstream_session_and_survive_single_delete(gateway: _Gateway, client: _Client) -> None:
    first = client.open()
    status, second, body = client.send("POST", None, {"id": 9, "method": "initialize", "params": {}})
    assert status == 200 and second is not None and second != first
    assert json.loads(body)["result"] == {"serverInfo": {"name": "dc"}}
    assert len(gateway.sessions) == 1

    assert client.send("POST", first, {"method": "notifications/initialized"})[0] == 202
    assert client.send("POST", second, {"method": "notifications/initialized"})[0] == 202
    assert client.call(first)[0] == 200
    assert client.call(second)[0] == 200
    assert list(gateway.sessions.values()) == [["notifications/initialized", "tools/call", "tools/call"]]

    assert client.send("DELETE", first)[0] == 200
    assert len(gateway.sessions) == 1
    assert client.call(second)[0] == 200

    gateway.restart()
    assert client.call(second)[0] == 200
    assert len(gateway.sessions) == 1


def test_conflicting_get_stream_returns_method_not_allowed(gateway: _Gateway, client: _Client) -> None:
    session = client.open()
    gateway.conflict_on_get = True
    assert client.send("GET", session)[0] == 405
