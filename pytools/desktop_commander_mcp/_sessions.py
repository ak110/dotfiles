"""上流のsupergatewayが失ったセッションを作り直し、クライアントの要求を送り直す。  pyfltr: allow-comment

supergatewayはセッションをメモリだけに持つため、再起動と無操作の時間切れで失い、以後の要求へ404を返す。
MCPの仕様ではクライアントが404を受けて初期化し直すが、Geminiは古いセッションIDを同じ会話で使い続ける。
そのため、クライアントのセッションIDを保ったまま、上流のセッションだけをここで作り直す。
"""

import collections
import collections.abc
import http.client
import json
import threading

SESSION_HEADER = "Mcp-Session-Id"
_VERSION_HEADER = "MCP-Protocol-Version"
# 仕様は、ヘッダーがない要求をこの版とみなすよう定めている。  pyfltr: allow-comment
_DEFAULT_VERSION = "2025-03-26"
_LOST_MESSAGE = b"Session not found"
_REQUEST_TIMEOUT = 120
_RENEW_TIMEOUT = 60
# 消えても次の404で作り直せる対応表なので、古いものから捨ててよい。  pyfltr: allow-comment
_ALIAS_LIMIT = 256

type Forwarded = tuple[http.client.HTTPConnection, http.client.HTTPResponse, bytes]


class UpstreamSessions:
    def __init__(self, host: str, port: int) -> None:
        self._host = host
        self._port = port
        self._aliases: collections.OrderedDict[str, str] = collections.OrderedDict()
        self._renewing = threading.Lock()

    def forward(self, method: str, body: bytes, headers: dict[str, str]) -> Forwarded:
        # 3つ目は判定のために先に読んだ応答本文で、接続は呼び出し元が閉じる。  pyfltr: allow-comment
        session = next((value for key, value in headers.items() if key.lower() == SESSION_HEADER.lower()), None)
        if session is None:
            return *self._send(method, body, headers), b""
        current = self._aliases.get(session, session)
        connection, response = self._send(method, body, _with_session(headers, current))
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
            current = self._aliases.get(session, session)
            if current != lost:
                # 並行する別の要求が先に作り直した。  pyfltr: allow-comment
                return current
            try:
                renewed = self._initialize(headers)
            except (OSError, http.client.HTTPException) as error:
                print(f"session renewal failed: {error}")
                return None
            if renewed is None:
                print("session renewal failed: upstream rejected initialize")
                return None
            self._aliases[session] = renewed
            self._aliases.move_to_end(session)
            while len(self._aliases) > _ALIAS_LIMIT:
                self._aliases.popitem(last=False)
            print(f"session renewed: {session[:8]} -> {renewed[:8]}")
            return renewed

    def _initialize(self, headers: dict[str, str]) -> str | None:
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
        status, renewed = self._exchange(initialize, common)
        if status != http.HTTPStatus.OK or not renewed:
            return None
        initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        status, _ = self._exchange(initialized, {**common, SESSION_HEADER: renewed, _VERSION_HEADER: version})
        return renewed if status == http.HTTPStatus.ACCEPTED else None

    def _exchange(self, message: collections.abc.Mapping[str, object], headers: dict[str, str]) -> tuple[int, str | None]:
        connection, response = self._send("POST", json.dumps(message).encode(), headers, _RENEW_TIMEOUT)
        try:
            response.read()
            return response.status, response.getheader(SESSION_HEADER)
        finally:
            connection.close()


def _with_session(headers: dict[str, str], session: str) -> dict[str, str]:
    return {key: session if key.lower() == SESSION_HEADER.lower() else value for key, value in headers.items()}
