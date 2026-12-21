"""上流のsupergatewayへの複数接続を1つの共有セッションへ集約し、消失時は作り直して再送する。  pyfltr: allow-comment

supergatewayはセッションをメモリだけに持つため、再起動と無操作の時間切れで失い、以後の要求へ404を返す。
加えてGeminiなどの外部MCPクライアントは複数のワーカー接続から個別にinitializeを送るため、そのまま中継すると
desktop-commanderの子プロセスが接続ごとに分かれ、start_processのPIDを別接続から参照できなくなる。
そのため有効な上流セッションを1つだけ共有してクライアント別名を対応付け、消失時は共有セッションを作り直す。
"""

import collections
import collections.abc
import http.client
import json
import secrets
import threading

SESSION_HEADER = "Mcp-Session-Id"
_VERSION_HEADER = "MCP-Protocol-Version"
# 仕様は、ヘッダーがない要求をこの版とみなすよう定めている。  pyfltr: allow-comment
_DEFAULT_VERSION = "2025-03-26"
_LOST_MESSAGE = b"Session not found"
_REQUEST_TIMEOUT = 120
_RENEW_TIMEOUT = 60
_PROBE_TIMEOUT = 5
# 消えても次の404で作り直せる対応表なので、古いものから捨ててよい。  pyfltr: allow-comment
_ALIAS_LIMIT = 256


class _LocalExchange:
    def __init__(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.status = status
        self._headers = headers

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self._headers)

    def read(self, _amt: int | None = None) -> bytes:
        return b""

    def close(self) -> None:
        return None


type Forwarded = tuple[
    http.client.HTTPConnection | _LocalExchange,
    http.client.HTTPResponse | _LocalExchange,
    bytes,
]


def _local_response(status: int, headers: dict[str, str], payload: bytes) -> Forwarded:
    items = [*headers.items(), ("Content-Length", str(len(payload)))]
    exchange = _LocalExchange(status, items)
    return exchange, exchange, payload


def _parse_json_object(body: bytes) -> dict[str, object] | None:
    if not body:
        return None
    try:
        parsed = json.loads(body.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_init_result(payload: bytes) -> object:
    parsed = _parse_json_object(payload)
    if parsed is not None and "result" in parsed:
        return parsed["result"]
    result: object = {}
    for raw_line in payload.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line.startswith("data:"):
            continue
        item = _parse_json_object(line.removeprefix("data:").strip().encode("utf-8"))
        if item is not None and "result" in item:
            result = item["result"]
    return result


class UpstreamSessions:
    def __init__(self, host: str, port: int) -> None:
        self._host = host
        self._port = port
        self._aliases: collections.OrderedDict[str, str] = collections.OrderedDict()
        self._shared_session: str | None = None
        self._init_result: object = {}
        self._upstream_initialized = False
        self._renewing = threading.Lock()

    def forward(self, method: str, body: bytes, headers: dict[str, str]) -> Forwarded:
        # 3つ目は判定のために先に読んだ応答本文で、接続は呼び出し元が閉じる。  pyfltr: allow-comment
        session = next((value for key, value in headers.items() if key.lower() == SESSION_HEADER.lower()), None)
        message = _parse_json_object(body) if method == "POST" else None
        if session is None:
            if message is not None and message.get("method") == "initialize":
                return self._forward_initialize(body, headers, message)
            return *self._send(method, body, headers), b""
        if method == "DELETE":
            return self._forward_delete(session, headers)
        if message is not None and message.get("method") == "notifications/initialized":
            return self._forward_initialized_notification(session, body, headers)
        current = self._target_session(session)
        connection, response = self._send(method, body, _with_session(headers, current))
        if method == "GET":
            return self._handle_get_response(current, connection, response)
        # 作り直すのはPOSTだけにする。GETの待ち受けで作ると、使われない会話の分まで子プロセスが残る。  pyfltr: allow-comment
        if method != "POST" or response.status != http.HTTPStatus.NOT_FOUND:
            return connection, response, b""
        payload = response.read()
        if _LOST_MESSAGE not in payload:
            return connection, response, payload
        renewed = self._renew(session, current, headers)
        if renewed is None:
            return connection, response, payload
        connection.close()
        return *self._send(method, body, _with_session(headers, renewed)), b""

    def _target_session(self, session: str) -> str:
        with self._renewing:
            return self._aliases.get(session, session)

    def _record_alias_locked(self, client_session: str, upstream_session: str) -> None:
        self._aliases[client_session] = upstream_session
        self._aliases.move_to_end(client_session)
        while len(self._aliases) > _ALIAS_LIMIT:
            self._aliases.popitem(last=False)

    def _clear_lost_locked(self, lost: str) -> None:
        if self._shared_session == lost:
            self._shared_session = None
            self._upstream_initialized = False

    def _forward_initialize(self, body: bytes, headers: dict[str, str], message: dict[str, object]) -> Forwarded:
        with self._renewing:
            if self._shared_session is not None and self._probe_alive_locked(self._shared_session, headers):
                alias = f"proxy-{secrets.token_hex(16)}"
                self._record_alias_locked(alias, self._shared_session)
                synthesized: dict[str, object] = {"jsonrpc": "2.0", "result": self._init_result}
                if "id" in message:
                    synthesized["id"] = message["id"]
                return _local_response(
                    http.HTTPStatus.OK,
                    {"Content-Type": "application/json", SESSION_HEADER: alias},
                    json.dumps(synthesized).encode("utf-8"),
                )
            connection, response = self._send("POST", body, headers, _RENEW_TIMEOUT)
            payload = response.read()
            upstream = response.getheader(SESSION_HEADER)
            if response.status != http.HTTPStatus.OK or not upstream:
                return connection, response, payload
            content_type = response.getheader("Content-Type") or "application/json"
            connection.close()
            self._shared_session = upstream
            self._init_result = _extract_init_result(payload)
            self._upstream_initialized = False
            alias = f"proxy-{secrets.token_hex(16)}"
            self._record_alias_locked(alias, upstream)
            return _local_response(
                http.HTTPStatus.OK,
                {"Content-Type": content_type, SESSION_HEADER: alias},
                payload,
            )

    def _forward_initialized_notification(self, session: str, body: bytes, headers: dict[str, str]) -> Forwarded:
        with self._renewing:
            current = self._aliases.get(session, session)
            if self._shared_session == current and self._upstream_initialized:
                return _local_response(http.HTTPStatus.ACCEPTED, {SESSION_HEADER: session}, b"")
            connection, response = self._send("POST", body, _with_session(headers, current))
            if response.status != http.HTTPStatus.NOT_FOUND:
                if response.status < http.HTTPStatus.BAD_REQUEST and self._shared_session == current:
                    self._upstream_initialized = True
                return connection, response, b""
            payload = response.read()
            if _LOST_MESSAGE not in payload:
                return connection, response, payload
            connection.close()
            renewed = self._renew_locked(session, current, headers)
            if renewed is None:
                return _local_response(http.HTTPStatus.NOT_FOUND, {"Content-Type": "application/json"}, payload)
            return _local_response(http.HTTPStatus.ACCEPTED, {SESSION_HEADER: session}, b"")

    def _handle_get_response(
        self, current: str, connection: http.client.HTTPConnection, response: http.client.HTTPResponse
    ) -> Forwarded:
        if response.status == http.HTTPStatus.CONFLICT:
            response.read()
            connection.close()
            # 共有セッションで別接続が既にSSEのGETを開いている場合は仕様に沿い405を返す。  pyfltr: allow-comment
            return _local_response(http.HTTPStatus.METHOD_NOT_ALLOWED, {"Allow": "POST, DELETE"}, b"")
        if response.status == http.HTTPStatus.NOT_FOUND:
            payload = response.read()
            if _LOST_MESSAGE in payload:
                with self._renewing:
                    self._clear_lost_locked(current)
            return connection, response, payload
        return connection, response, b""

    def _forward_delete(self, session: str, headers: dict[str, str]) -> Forwarded:
        with self._renewing:
            current = self._aliases.get(session, session)
            alive = self._probe_alive_locked(current, headers)
            self._aliases.pop(session, None)
            if not alive:
                self._clear_lost_locked(current)
                return _local_response(http.HTTPStatus.NOT_FOUND, {"Content-Type": "text/plain"}, _LOST_MESSAGE)
            # 単一クライアント接続の終了で他の接続が共有中のdesktop-commanderを止めない。  pyfltr: allow-comment
            return _local_response(http.HTTPStatus.OK, {}, b"")

    def _probe_alive_locked(self, upstream: str, headers: dict[str, str]) -> bool:
        try:
            connection, response = self._send("GET", b"", _ensure_session(headers, upstream), _PROBE_TIMEOUT)
        except OSError, http.client.HTTPException:
            return False
        try:
            return response.status != http.HTTPStatus.NOT_FOUND
        finally:
            connection.close()

    def _send(
        self, method: str, body: bytes, headers: dict[str, str], timeout: float = _REQUEST_TIMEOUT
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        connection = http.client.HTTPConnection(self._host, self._port, timeout=timeout)
        try:
            connection.request(method, "/mcp", body=body, headers=headers)
            return connection, connection.getresponse()
        except BaseException:
            connection.close()
            raise

    def _renew(self, session: str, lost: str, headers: dict[str, str]) -> str | None:
        with self._renewing:
            return self._renew_locked(session, lost, headers)

    def _renew_locked(self, session: str, lost: str, headers: dict[str, str]) -> str | None:
        current = self._aliases.get(session, session)
        if current != lost:
            # 並行する別の要求が先に作り直した。  pyfltr: allow-comment
            return current
        if self._shared_session is not None and self._shared_session != lost:
            self._record_alias_locked(session, self._shared_session)
            return self._shared_session
        try:
            renewed, init_result = self._initialize(headers)
        except (OSError, http.client.HTTPException) as error:
            print(f"session renewal failed: {error}")
            return None
        if renewed is None:
            print("session renewal failed: upstream rejected initialize")
            return None
        self._shared_session = renewed
        self._init_result = init_result
        self._upstream_initialized = True
        for key in [alias for alias, target in self._aliases.items() if target == lost]:
            self._aliases[key] = renewed
        self._record_alias_locked(session, renewed)
        print(f"session renewed: {session[:8]} -> {renewed[:8]}")
        return renewed

    def _initialize(self, headers: dict[str, str]) -> tuple[str | None, object]:
        version = next((value for key, value in headers.items() if key.lower() == _VERSION_HEADER.lower()), _DEFAULT_VERSION)
        common = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Connection": "close"}
        initialize = {
            "jsonrpc": "2.0",
            "id": "mcp-auth-proxy-renew",
            "method": "initialize",
            "params": {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": {"name": "mcp-auth-proxy", "version": "1"},
            },
        }
        status, renewed, payload = self._exchange(initialize, common)
        if status != http.HTTPStatus.OK or not renewed:
            return None, {}
        initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        status, _, _ = self._exchange(initialized, {**common, SESSION_HEADER: renewed, _VERSION_HEADER: version})
        return (renewed, _extract_init_result(payload)) if status == http.HTTPStatus.ACCEPTED else (None, {})

    def _exchange(
        self, message: collections.abc.Mapping[str, object], headers: dict[str, str]
    ) -> tuple[int, str | None, bytes]:
        connection, response = self._send("POST", json.dumps(message).encode(), headers, _RENEW_TIMEOUT)
        try:
            payload = response.read()
            return response.status, response.getheader(SESSION_HEADER), payload
        finally:
            connection.close()


def _with_session(headers: dict[str, str], session: str) -> dict[str, str]:
    return {key: session if key.lower() == SESSION_HEADER.lower() else value for key, value in headers.items()}


def _ensure_session(headers: dict[str, str], session: str) -> dict[str, str]:
    updated = _with_session(headers, session)
    if not any(key.lower() == SESSION_HEADER.lower() for key in updated):
        updated[SESSION_HEADER] = session
    return updated
