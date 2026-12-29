"""supergatewayはセッションをメモリだけに持つため、再起動と無操作の時間切れで失い、以後の要求へ404を返す。
加えてGeminiなどの外部MCPクライアントは複数のワーカー接続から個別にinitializeを送るため、そのまま中継すると
desktop-commanderの子プロセスが接続ごとに分かれ、start_processのPIDを別接続から参照できなくなる。
上流は1つのセッションの中で応答先をJSON-RPCの`id`だけから決める。 pyfltr: allow-comment(外部制約)
"""

import collections
import collections.abc
import http.client
import itertools
import json
import logging
import os
import pathlib
import secrets
import threading

LOGGER = logging.getLogger("mcp-auth-proxy")
SESSION_HEADER = "Mcp-Session-Id"
_VERSION_HEADER = "MCP-Protocol-Version"
_DEFAULT_VERSION = "2025-03-26"
_LOST_MESSAGE = b"Session not found"
_REQUEST_TIMEOUT = 120
_RENEW_TIMEOUT = 60
_PROBE_TIMEOUT = 5
_ALIAS_LIMIT = 256
_ALIAS_PREFIX = "proxy-"
_REQUEST_LIMIT = 1024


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


class _Names:
    def __init__(self) -> None:
        self.ids: dict[str, object] = {}
        self.tokens: dict[str, object] = {}

    def restore(self, message: object) -> object:
        if isinstance(message, list):
            return [self.restore(item) for item in message]
        if not isinstance(message, dict):
            return message
        ident = message.get("id")
        if "method" not in message and isinstance(ident, str) and ident in self.ids:
            return {**message, "id": self.ids[ident]}
        params = message.get("params")
        if message.get("method") == "notifications/progress" and isinstance(params, dict):
            token = params.get("progressToken")
            if isinstance(token, str) and token in self.tokens:
                return {**message, "params": {**params, "progressToken": self.tokens[token]}}
        return message

    def restore_bytes(self, payload: bytes) -> bytes:
        parsed = _parse_json(payload)
        restored = self.restore(parsed)
        return payload if restored == parsed else json.dumps(restored).encode()

    def restore_event_line(self, line: bytes) -> bytes:
        prefix, separator, data = line.partition(b":")
        if prefix != b"data" or not separator:
            return line
        content = data.rstrip(b"\r\n")
        return b"data: " + self.restore_bytes(content.strip()) + data[len(content) :]


class _RestoredResponse:
    def __init__(self, response: http.client.HTTPResponse, names: _Names) -> None:
        self.status = response.status
        self._response = response
        self._names = names
        self._events = (response.getheader("Content-Type") or "").startswith("text/event-stream")

    def getheaders(self) -> list[tuple[str, str]]:
        return self._response.getheaders()

    def read(self, _amt: int | None = None) -> bytes:
        if self._events:
            return self._names.restore_event_line(self._response.readline())
        return self._names.restore_bytes(self._response.read())


type Forwarded = tuple[
    http.client.HTTPConnection | _LocalExchange,
    http.client.HTTPResponse | _LocalExchange | _RestoredResponse,
    bytes,
]


def _local_response(status: int, headers: dict[str, str], payload: bytes) -> Forwarded:
    items = [*headers.items(), ("Content-Length", str(len(payload)))]
    exchange = _LocalExchange(status, items)
    return exchange, exchange, payload


def _parse_json(body: bytes) -> object:
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None


def _parse_json_object(body: bytes) -> dict[str, object] | None:
    parsed = _parse_json(body)
    return parsed if isinstance(parsed, dict) else None


def _extract_init_result(payload: bytes) -> object:
    parsed = _parse_json_object(payload)
    if parsed is not None and "result" in parsed:
        return parsed["result"]
    result: object = {}
    for line in payload.split(b"\n"):
        if not line.startswith(b"data:"):
            continue
        item = _parse_json_object(line.removeprefix(b"data:").strip())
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
        self._creating = threading.Lock()
        self._notifying = threading.Lock()
        self._id_prefix = f"mcp-auth-proxy-{secrets.token_hex(8)}"
        self._serial = itertools.count(1)
        self._requests: collections.OrderedDict[tuple[str, str], str] = collections.OrderedDict()
        self._requests_lock = threading.Lock()
        self._record: pathlib.Path | None = None

    def restore(self, record: pathlib.Path) -> None:
        with self._renewing:
            self._record = record
            try:
                saved = _parse_json_object(record.read_bytes())
            except FileNotFoundError:
                return
            except OSError as error:
                LOGGER.warning("session record unreadable: %s", error)
                return
            if saved is not None and isinstance(session := saved.get("session"), str) and "result" in saved:
                self._shared_session = session
                self._init_result = saved["result"]
                self._upstream_initialized = saved.get("initialized", True) is True

    def _share_locked(self, session: str, init_result: object) -> None:
        self._shared_session = session
        self._init_result = init_result
        self._upstream_initialized = False
        self._notifying = threading.Lock()
        self._save_locked()

    def _save_locked(self) -> None:
        if self._record is None:
            return
        pending = self._record.with_name(self._record.name + ".tmp")
        try:
            if self._shared_session is None:
                self._record.unlink(missing_ok=True)
                return
            record = {"session": self._shared_session, "result": self._init_result, "initialized": self._upstream_initialized}
            pending.write_text(json.dumps(record), encoding="utf-8")
            os.replace(pending, self._record)
        except OSError as error:
            LOGGER.warning("session record not saved: %s", error)

    def _resolve_locked(self, session: str) -> str:
        if session not in self._aliases and session.startswith(_ALIAS_PREFIX) and self._shared_session is not None:
            return self._shared_session
        return self._aliases.get(session, session)

    def forward(self, method: str, body: bytes, headers: dict[str, str]) -> Forwarded:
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
        names = _Names()
        if method == "POST":
            body = self._rename(session, body, names)
        current = self._target_session(session)
        connection, response = self._send(method, body, _with_session(headers, current))
        if method == "GET":
            return self._handle_get_response(current, connection, response)
        if method != "POST" or response.status != http.HTTPStatus.NOT_FOUND:
            return connection, _RestoredResponse(response, names) if names.ids else response, b""
        payload = names.restore_bytes(response.read())
        if _LOST_MESSAGE not in payload:
            return connection, response, payload
        connection.close()
        renewed = self._renew(session, current, headers)
        if renewed is None:
            return connection, response, payload
        connection, response = self._send(method, body, _with_session(headers, renewed))
        return connection, _RestoredResponse(response, names) if names.ids else response, b""

    def _rename(self, session: str, body: bytes, names: _Names) -> bytes:
        parsed = _parse_json(body)
        messages = parsed if isinstance(parsed, list) else [parsed]
        changed = False
        for message in messages:
            if not isinstance(message, dict) or "method" not in message:
                continue
            params = message.get("params")
            if message.get("id") is not None:
                unique = f"{self._id_prefix}-{next(self._serial)}"
                names.ids[unique] = message["id"]
                self._record_request(session, message["id"], unique)
                message["id"] = unique
                changed = True
                meta = params.get("_meta") if isinstance(params, dict) else None
                if isinstance(meta, dict) and meta.get("progressToken") is not None:
                    names.tokens[unique] = meta["progressToken"]
                    meta["progressToken"] = unique
            elif message["method"] == "notifications/cancelled" and isinstance(params, dict):
                with self._requests_lock:
                    target = self._requests.get((session, json.dumps(params.get("requestId"))))
                if target is not None:
                    params["requestId"] = target
                    changed = True
        return json.dumps(parsed).encode() if changed else body

    def _record_request(self, session: str, original: object, unique: str) -> None:
        key = (session, json.dumps(original))
        with self._requests_lock:
            self._requests[key] = unique
            self._requests.move_to_end(key)
            while len(self._requests) > _REQUEST_LIMIT:
                self._requests.popitem(last=False)

    def _target_session(self, session: str) -> str:
        with self._renewing:
            return self._resolve_locked(session)

    def _record_alias_locked(self, client_session: str, upstream_session: str) -> None:
        self._aliases[client_session] = upstream_session
        self._aliases.move_to_end(client_session)
        while len(self._aliases) > _ALIAS_LIMIT:
            self._aliases.popitem(last=False)

    def _clear_lost_locked(self, lost: str) -> None:
        if self._shared_session == lost:
            self._shared_session = None
            self._upstream_initialized = False
            self._save_locked()

    def _forward_initialize(self, body: bytes, headers: dict[str, str], message: dict[str, object]) -> Forwarded:
        with self._creating, self._renewing:
            if self._shared_session is not None and self._probe_alive_locked(self._shared_session, headers):
                alias = f"{_ALIAS_PREFIX}{secrets.token_hex(16)}"
                self._record_alias_locked(alias, self._shared_session)
                synthesized: dict[str, object] = {"jsonrpc": "2.0", "result": self._init_result}
                if "id" in message:
                    synthesized["id"] = message["id"]
                return _local_response(
                    http.HTTPStatus.OK,
                    {"Content-Type": "application/json", SESSION_HEADER: alias},
                    json.dumps(synthesized).encode("utf-8"),
                )
            if self._shared_session is not None:
                self._clear_lost_locked(self._shared_session)
            connection, response = self._send("POST", body, headers, _RENEW_TIMEOUT)
            payload = response.read()
            upstream = response.getheader(SESSION_HEADER)
            if response.status != http.HTTPStatus.OK or not upstream:
                return connection, response, payload
            content_type = response.getheader("Content-Type") or "application/json"
            connection.close()
            self._share_locked(upstream, _extract_init_result(payload))
            alias = f"{_ALIAS_PREFIX}{secrets.token_hex(16)}"
            self._record_alias_locked(alias, upstream)
            return _local_response(
                http.HTTPStatus.OK,
                {"Content-Type": content_type, SESSION_HEADER: alias},
                payload,
            )

    def _forward_initialized_notification(self, session: str, body: bytes, headers: dict[str, str]) -> Forwarded:
        while True:
            with self._renewing:
                notifying = self._notifying
            with notifying:
                with self._renewing:
                    if notifying is not self._notifying:
                        continue
                    current = self._resolve_locked(session)
                    if self._shared_session == current and self._upstream_initialized:
                        return _local_response(http.HTTPStatus.ACCEPTED, {SESSION_HEADER: session}, b"")
                connection, response = self._send("POST", body, _with_session(headers, current))
                if response.status != http.HTTPStatus.NOT_FOUND:
                    with self._renewing:
                        if (
                            response.status < http.HTTPStatus.BAD_REQUEST
                            and self._shared_session == current
                            and notifying is self._notifying
                        ):
                            self._upstream_initialized = True
                            self._save_locked()
                    return connection, response, b""
                payload = response.read()
                if _LOST_MESSAGE not in payload:
                    return connection, response, payload
                connection.close()
            if self._renew(session, current, headers) is None:
                return _local_response(http.HTTPStatus.NOT_FOUND, {"Content-Type": "application/json"}, payload)
            return _local_response(http.HTTPStatus.ACCEPTED, {SESSION_HEADER: session}, b"")

    def _handle_get_response(
        self, current: str, connection: http.client.HTTPConnection, response: http.client.HTTPResponse
    ) -> Forwarded:
        if response.status == http.HTTPStatus.CONFLICT:
            response.read()
            connection.close()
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
            current = self._resolve_locked(session)
            alive = self._probe_alive_locked(current, headers)
            self._aliases.pop(session, None)
            if not alive:
                self._clear_lost_locked(current)
                return _local_response(http.HTTPStatus.NOT_FOUND, {"Content-Type": "text/plain"}, _LOST_MESSAGE)
            return _local_response(http.HTTPStatus.OK, {}, b"")

    def _probe_alive_locked(self, upstream: str, headers: dict[str, str]) -> bool:
        try:
            connection, response = self._send("GET", b"", _ensure_session(headers, upstream), _PROBE_TIMEOUT)
        except TimeoutError:
            return True
        try:
            if response.length is not None and not (response.getheader("Content-Type") or "").startswith("text/event-stream"):
                response.read()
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
        version = next((value for key, value in headers.items() if key.lower() == _VERSION_HEADER.lower()), _DEFAULT_VERSION)
        common = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Connection": "close"}
        with self._creating:
            with self._renewing:
                self._clear_lost_locked(lost)
                renewed = self._shared_session
            if renewed is None:
                renewed, init_result = self._initialize(version, common)
                if renewed is None:
                    LOGGER.error("session renewal failed: upstream rejected initialize")
                    return None
                with self._renewing:
                    self._share_locked(renewed, init_result)
            with self._renewing:
                notifying = self._notifying
        with notifying:
            with self._renewing:
                if notifying is not self._notifying or self._shared_session != renewed:
                    return None
                accepted = self._upstream_initialized
            if not accepted:
                initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
                try:
                    status, _, _ = self._exchange(initialized, {**common, SESSION_HEADER: renewed, _VERSION_HEADER: version})
                    accepted = status == http.HTTPStatus.ACCEPTED
                finally:
                    if not accepted:
                        with self._renewing:
                            if notifying is self._notifying:
                                self._clear_lost_locked(renewed)
            with self._renewing:
                if not accepted or notifying is not self._notifying or self._shared_session != renewed:
                    return None
                if not self._upstream_initialized:
                    self._upstream_initialized = True
                    self._save_locked()
                for key in [alias for alias, target in self._aliases.items() if target == lost]:
                    self._aliases[key] = renewed
                self._record_alias_locked(session, renewed)
            LOGGER.info("session renewed: %s -> %s", session[:8], renewed[:8])
            return renewed

    def _initialize(self, version: str, common: dict[str, str]) -> tuple[str | None, object]:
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
        return renewed, _extract_init_result(payload)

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
