import collections.abc
import concurrent.futures
import contextlib
import html
import http.client
import http.server
import json
import logging
import pathlib
import queue
import re
import socket
import threading
import time
import types
import urllib.parse

import pytest

from pytools.desktop_commander_mcp import _sessions, server

_TOKEN = "test-bearer"


class _Gateway(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _GatewayHandler)
        self.sessions: dict[str, list[str]] = {}
        self.initialize_params: list[dict[str, object]] = []
        self.accepts_initialize = True
        self.http_fault: str | None = None
        self.conflict_on_get = False
        self.probes = 0
        self.notification = threading.Event()
        self.release_notification = threading.Event()
        self.release_notification.set()
        self.get_released: threading.Event | None = None
        self.streams: dict[object, queue.SimpleQueue[list[dict[str, object]]]] = {}
        self.cancelled: list[object] = []
        self.requests: list[dict[str, object]] = []
        self.both_waiting = threading.Barrier(2)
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
        self.gateway.probes += 1
        if self.gateway.http_fault:
            self._fault(self.gateway.http_fault)
            return
        if self.gateway.get_released is not None:
            self.gateway.get_released.wait()
            return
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
            if self.gateway.http_fault:
                self._fault(self.gateway.http_fault)
                return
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
        elif message["method"] in {"broken", "truncated"}:
            self._fault(message["method"])
        elif message["method"] == "unknown":
            self._reply(404, {"error": {"code": -32601, "message": "Method not found"}}, session)
        elif message["method"] == "tools/slow":
            self._reply_after_other_request(message)
        else:
            if message["method"] == "notifications/initialized":
                self.gateway.notification.set()
                self.gateway.release_notification.wait()
            if message["method"] == "notifications/cancelled":
                self.gateway.cancelled.append(message["params"]["requestId"])
            self.gateway.sessions[session].append(message["method"])
            if "id" in message:
                self.gateway.requests.append(message)
                self._reply(200, {"id": message["id"], "result": "ok"}, session)
            else:
                self._reply(202, None, session)

    def _fault(self, kind: str) -> None:
        self.wfile.write(b"bad status\r\n\r\n" if kind == "broken" else b"HTTP/1.0 200 OK\r\nContent-Length: 10\r\n\r\nx")

    def _reply_after_other_request(self, message: dict[str, object]) -> None:
        stream: queue.SimpleQueue[list[dict[str, object]]] = queue.SimpleQueue()
        self.gateway.streams[message["id"]] = stream
        self.gateway.both_waiting.wait()
        params = message["params"]
        assert isinstance(params, dict)
        progress: dict[str, object] = {
            "method": "notifications/progress",
            "params": {"progressToken": params["_meta"]["progressToken"]},
        }
        self.gateway.streams[message["id"]].put([progress, {"id": message["id"], "result": params["name"]}])
        events = stream.get()
        data = b"".join(b"event: message\ndata: " + json.dumps(event).encode() + b"\n\n" for event in events)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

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
        self.port = port

    def send(
        self, method: str, session: str | None, message: dict[str, object] | None = None, token: str = _TOKEN
    ) -> tuple[int, str | None, bytes]:
        headers = {"Authorization": f"Bearer {token}", "MCP-Protocol-Version": "2025-11-25"}
        if session is not None:
            headers["Mcp-Session-Id"] = session
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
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
    proxy = server.ProxyServer(("127.0.0.1", 0), server.Handler)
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
    client.open()
    assert gateway.probes == 0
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


@pytest.mark.parametrize("renew", [False, True])
def test_slow_notification_allows_other_clients(gateway: _Gateway, client: _Client, renew: bool) -> None:
    first = client.open()
    if renew:
        gateway.restart()
    gateway.release_notification.clear()
    with concurrent.futures.ThreadPoolExecutor() as pool:
        pending = pool.submit(client.send, "POST", first, {"method": "notifications/initialized"})
        try:
            gateway.notification.wait()
            second = client.open()
            assert client.send("GET", second)[0] == 200
            assert client.send("DELETE", second)[0] == 200
            assert not pending.done()
        finally:
            gateway.release_notification.set()
        assert pending.result()[0] == 202
    assert list(gateway.sessions.values()) == [["notifications/initialized"]]


@pytest.mark.parametrize("method", ["broken", "truncated"])
def test_bad_upstream_response_returns_bad_gateway(gateway: _Gateway, client: _Client, method: str) -> None:
    session = client.open()
    assert client.call(session, method)[0] == 502
    gateway.http_fault = method
    assert client.send("DELETE", session)[0] == 502
    gateway.restart()
    assert client.call(session)[0] == 502


def test_slow_probe_keeps_the_shared_session(gateway: _Gateway, client: _Client, monkeypatch: pytest.MonkeyPatch) -> None:
    first = client.open()
    monkeypatch.setattr(_sessions, "_PROBE_TIMEOUT", 0.1)
    gateway.get_released = threading.Event()
    try:
        second = client.open()
        assert client.send("DELETE", first)[0] == 200
    finally:
        gateway.get_released.set()
    assert client.call(second)[0] == 200
    assert len(gateway.initialize_params) == 1


def test_restarted_proxy_keeps_the_upstream_session(
    gateway: _Gateway, client: _Client, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    def restart_proxy() -> None:
        sessions = _sessions.UpstreamSessions("127.0.0.1", gateway.server_port)
        sessions.restore(tmp_path / "upstream_session.json")
        monkeypatch.setattr(server, "_upstream", sessions)

    restart_proxy()
    session = client.open()
    notification: dict[str, object] = {"method": "notifications/initialized"}
    assert client.send("POST", session, notification)[0] == 202
    call: dict[str, object] = {"id": 7, "method": "tools/call", "params": {"_meta": {"progressToken": 1}}}
    assert client.send("POST", session, call)[0] == 200
    restart_proxy()
    assert client.send("POST", session, call)[0] == 200
    before, after = gateway.requests
    assert before["id"] != after["id"] and before["params"] != after["params"]
    status, other, body = client.send("POST", None, {"id": 2, "method": "initialize", "params": {}})
    assert status == 200 and other != session
    assert client.send("POST", other, notification)[0] == 202
    assert next(iter(gateway.sessions.values())).count("notifications/initialized") == 1
    assert json.loads(body)["result"] == {"serverInfo": {"name": "dc"}}
    assert len(gateway.initialize_params) == 1

    gateway.restart()
    restart_proxy()
    assert client.call(session)[0] == 200
    assert len(gateway.sessions) == 1


def test_initialize_result_keeps_unicode_line_separator() -> None:
    payload = 'event: message\r\ndata: {"id":0,"result":{"instructions":"a\u2028b"}}\r\n\r\n'.encode()
    assert _sessions._extract_init_result(payload) == {"instructions": "a\u2028b"}  # noqa: SLF001


def test_same_request_id_of_two_clients_returns_to_each_client(gateway: _Gateway, client: _Client) -> None:
    sessions = {name: client.open() for name in ("first", "second")}

    def call(name: str) -> list[dict[str, object]]:
        params = {"name": name, "_meta": {"progressToken": 1}}
        status, _, body = client.send("POST", sessions[name], {"id": 1, "method": "tools/slow", "params": params})
        assert status == 200
        lines = body.decode().splitlines()
        assert lines.count("event: message") == 2
        return [json.loads(line.removeprefix("data: ")) for line in lines if line.startswith("data: ")]

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        results = dict(zip(sessions, pool.map(call, sessions), strict=True))

    progress = {"method": "notifications/progress", "params": {"progressToken": 1}}
    assert results == {name: [progress, {"id": 1, "result": name}] for name in sessions}


def test_cancellation_reaches_only_the_request_of_its_client(gateway: _Gateway, client: _Client) -> None:
    first, second = client.open(), client.open()
    client.call(first)
    cancel: dict[str, object] = {"method": "notifications/cancelled", "params": {"requestId": 7}}
    assert client.send("POST", second, cancel)[0] == 202
    assert client.send("POST", first, cancel)[0] == 202
    assert gateway.cancelled == [7, gateway.requests[0]["id"]]


def test_conflicting_get_stream_returns_method_not_allowed(gateway: _Gateway, client: _Client) -> None:
    session = client.open()
    gateway.conflict_on_get = True
    assert client.send("GET", session)[0] == 405


def _register_client(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, redirect: str) -> None:
    (tmp_path / "owner_code").write_text("correct", encoding="utf-8")
    (tmp_path / "cookie_secret").write_text("secret", encoding="utf-8")
    (tmp_path / "store.json").write_text(
        json.dumps(
            {"clients": {"cli": {"secret": "s", "redirect_uris": [redirect]}}, "codes": {}, "access": {}, "refresh": {}}
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "OWNER_CODE_FILE", str(tmp_path / "owner_code"))
    monkeypatch.setattr(server, "COOKIE_SECRET_FILE", str(tmp_path / "cookie_secret"))
    monkeypatch.setattr(server, "_auth_fails", {})


def test_failed_approval_keeps_the_form_and_tells_what_to_do(
    client: _Client, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    redirect = "https://client.example/callback"
    _register_client(monkeypatch, tmp_path, redirect)
    fields = {
        "client_id": "cli",
        "redirect_uri": redirect,
        "state": "state<1>",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
        "resource": "https://pc.example/mcp",
    }

    def approve(code: str, **changes: str) -> tuple[int, str]:
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", client.port, timeout=10)) as connection:
            form = urllib.parse.urlencode({**fields, "owner_code": code, **changes})
            connection.request("POST", "/oauth/authorize", form, {"Content-Type": "application/x-www-form-urlencoded"})
            response = connection.getresponse()
            return response.status, html.unescape(response.read().decode())

    status, page = approve("wrong")
    assert status == 403
    assert "owner_codeが違います" in page
    assert 'name="owner_code"' in page
    assert "wrong" not in page
    for name, value in fields.items():
        assert f'name="{name}" value="{value}"' in page
    assert approve("wrong", redirect_uri="https://evil.example/") == (403, '{"error": "access_denied"}')
    for _ in range(server.AUTH_FAIL_MAX):
        approve("wrong")
    status, page = approve("correct")
    assert status == 429
    assert f"約{server.AUTH_FAIL_WINDOW // 60}分後に入力し直してください" in page
    assert 'name="owner_code"' in page


def test_owner_can_approve_while_others_keep_failing(
    client: _Client, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    redirect = "https://client.example/callback"
    _register_client(monkeypatch, tmp_path, redirect)
    clock = [1000.0]
    monkeypatch.setattr(server, "time", types.SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))

    def approve(code: str, forwarded: str) -> tuple[int, str | None]:
        connection = http.client.HTTPConnection("127.0.0.1", client.port, timeout=10)
        try:
            form = urllib.parse.urlencode({"client_id": "cli", "redirect_uri": redirect, "owner_code": code})
            connection.request(
                "POST",
                "/oauth/authorize",
                form,
                {"Content-Type": "application/x-www-form-urlencoded", "X-Forwarded-For": forwarded},
            )
            response = connection.getresponse()
            response.read()
            return response.status, response.getheader("Retry-After")
        finally:
            connection.close()

    for number in range(server.AUTH_FAIL_MAX):
        assert approve("wrong", f"198.51.100.{number}, 203.0.113.1") == (403, None)
        assert approve("wrong", f"2001:db8::{number + 1}") == (403, None)
        assert approve("wrong", "::ffff:198.51.100.200") == (403, None)
    limit = str(server.AUTH_FAIL_WINDOW)
    assert approve("correct", "203.0.113.1") == (429, limit)
    assert approve("correct", "2001:db8::ffff") == (429, limit)
    assert approve("correct", "198.51.100.200") == (429, limit)

    assert approve("correct", "::ffff:192.0.2.1")[0] == 302

    clock[0] += server.AUTH_FAIL_WINDOW + 1
    assert approve("correct", "203.0.113.1")[0] == 302


def test_idle_connections_do_not_add_threads_beyond_the_limit() -> None:
    proxy = server.ProxyServer(("127.0.0.1", 0), server.Handler, limit=1)

    def healthy() -> bool:
        connection = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=10)
        with contextlib.closing(connection):
            try:
                connection.request("GET", "/healthz")
                return connection.getresponse().status == 200
            except ConnectionError:
                return False

    with _serving(proxy):
        with socket.create_connection(("127.0.0.1", proxy.server_port), timeout=10):
            assert not healthy()
        while not healthy():
            time.sleep(0.01)


@pytest.mark.parametrize(
    ("path", "expected"),
    [("/healthz", "INFO 127.0.0.1 GET /healthz"), ("/none?code=value", "WARNING 127.0.0.1 [redacted]")],
)
def test_log_shows_when_and_how_severe(client: _Client, capsys: pytest.CaptureFixture[str], path: str, expected: str) -> None:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    root.handlers = []
    try:
        server.configure_logging()
        connection = http.client.HTTPConnection("127.0.0.1", client.port, timeout=10)
        with contextlib.closing(connection):
            connection.request("GET", path)
            connection.getresponse().read()
    finally:
        root.handlers = handlers
        root.setLevel(level)
    line = capsys.readouterr().out
    assert re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4} ", line)
    assert expected in line and "value" not in line
