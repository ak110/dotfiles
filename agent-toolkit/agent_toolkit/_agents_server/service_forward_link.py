from __future__ import annotations

import contextlib
import datetime
import json
import os
import pathlib
import secrets
import subprocess
import sys
import threading
import time
import traceback
import uuid
from typing import Any

from agent_toolkit._agents_server import (
    logging_config,
    service_forward_delivery,
    service_transport,
    service_types,
    service_wire,
)
from agent_toolkit._common import plugin_environment, runtime_environment
from agent_toolkit._common.next_action import with_next_action

_STALL_SECONDS = 10.0
PROBE_SECONDS = 10.0
START_WAIT_SECONDS = 210.0
"""`start`の応答を、最初の生存確認の失敗から待つ秒数。  pyfltr: allow-comment

2026-12-22の記録では、時間切れの後に出し直した`start`が成功するまで最大185秒だった。
"""


def _probe(target: service_types.GenerationTarget) -> str | None:
    return service_forward_delivery.probe(target, PROBE_SECONDS)


class StartupDiscovery:
    def __init__(self, caller: runtime_environment.CallerContext, root: pathlib.Path, python: pathlib.Path) -> None:
        self._caller = caller
        self._root = root
        self._python = python
        self._process: subprocess.Popen[bytes] | None = None
        self._io = threading.Lock()

    def start(self) -> bool:
        if self._process is None:
            try:
                self._process = subprocess.Popen(
                    [str(self._python), "-m", "agent_toolkit._agents_server.mcp_discovery"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    cwd=self._root,
                    env=plugin_environment.direct_environment(self._root, self._caller.environment),
                )
            except OSError:
                return False
        return True

    def exchange(self, message: dict) -> dict | None:
        with self._io:
            process = self._process
            assert process is not None and process.stdin is not None and process.stdout is not None
            try:
                process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
                process.stdin.flush()
                if "id" not in message:
                    return {}
                response = json.loads(process.stdout.readline())
            except OSError, ValueError:
                return None
            return response if isinstance(response, dict) and response.get("id") == message["id"] else None

    def stop_discovery(self) -> None:
        process = self._process
        if process is not None:
            # pyfltr: allow-comment readyの到着時はローカル応答を待たず、進行中の読取を解いて要求を管理サービスへ渡す。
            process.kill()
            with self._io, contextlib.suppress(BrokenPipeError), process:
                pass


class HandshakeInterrupted(ConnectionError):
    pass


class ForwardDiagnostics:
    """転送側の要求単位の失敗と異常終了を、管理サービスと同じ起動単位の終了診断へ残す。

    ホストのMCPログは転送側の標準エラーを残さないため、ここが転送側の失敗を後から調べる唯一の記録になる。
    正常な接続ではファイルを作らず、最初の失敗のときに作る。保持期間と容量の上限は管理サービスの終了診断と同じ掃引が持つ。
    記録先を決められないときも転送は続け、標準エラーへだけ残す。  pyfltr: allow-comment
    """

    def __init__(self, caller: runtime_environment.CallerContext) -> None:
        self._caller = caller
        self._stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S%f")
        self.path: pathlib.Path | None = None
        self._started = False
        self._lock = threading.Lock()

    def record(self, event: str, error: BaseException | None = None, **fields: Any) -> None:
        if error is not None:
            fields |= {
                "error": f"{type(error).__name__}: {error}"[: logging_config.MESSAGE_LIMIT],
                "traceback": "".join(traceback.format_exception(error))[-logging_config.MESSAGE_LIMIT :],
            }
        with contextlib.suppress(OSError, ValueError):
            print(f"転送側の失敗: event={event} {fields.get('error', '')}", file=sys.stderr, flush=True)
        with self._lock:
            if not self._started:
                self._started = True
                try:
                    with runtime_environment.bind(self._caller):
                        self.path = logging_config.instance_path(
                            f"{self._stamp}-{os.getpid()}-forwarder-{secrets.token_hex(4)}"
                        )
                except (OSError, ValueError) as failure:
                    with contextlib.suppress(OSError, ValueError):
                        print(f"転送側の終了診断の記録先を決められません: {failure}", file=sys.stderr, flush=True)
                    return
                logging_config.append_instance_event(
                    self.path,
                    writer="forwarder",
                    event="started",
                    pid=os.getpid(),
                    parent_pid=os.getppid(),
                    connection_id=self._caller.connection_id,
                    cwd=str(self._caller.cwd),
                )
                with contextlib.suppress(OSError, ValueError):
                    print(f"転送側の終了診断: {self.path}", file=sys.stderr, flush=True)
            path = self.path
        if path is not None:
            logging_config.append_instance_event(path, writer="forwarder", event=event, **fields)


def request_failure(identifier: str | int, method: object, error: BaseException, *, sent: bool) -> dict:
    outcome = "管理サービスへ送った後のため、実行の成否は未確定です" if sent else "管理サービスへは未送信で、実行していません"
    message = f"転送プロセスが{method}の処理中に失敗しました（{type(error).__name__}: {error}）。{outcome}。"
    next_action = (
        "同じ接続で他の要求は続けて使えます。未確定なら再送せず`atk agents show <session_id>`で状態を確かめてください。"
        "未送信なら再送できます。繰り返し失敗する場合はCLI（`atk agents send-message`など）で代替し、"
        "標準エラーに表示した転送側の終了診断のパスを添えて報告してください"
    )
    return {
        "jsonrpc": "2.0",
        "id": identifier,
        "error": {"code": -32603, "message": with_next_action(message, next_action), "data": {"next_action": next_action}},
    }


class Forwarder:
    def __init__(self, caller: runtime_environment.CallerContext) -> None:
        self.caller = caller
        self.condition = threading.Condition()
        self.peer: Any = None
        self._draining_peer: Any = None
        self.pending: dict[str | int, str] = {}
        self._pending_tool_calls: dict[str | int, tuple[str, bool, str | None, str | None, str | None]] = {}
        self._pending_send_deliveries: dict[str, str] = {}
        self.initialize: dict | None = None
        self._pending_initialization: dict[str | int, dict] = {}
        self.initialized = False
        self.input_closed = False
        self.closed = False
        self.failure: Exception | None = None
        self.progress = 0
        self.target: service_types.GenerationTarget | None = None
        self.sent_at: dict[str | int, float] = {}
        self._start_stalls: dict[str | int, tuple[float, str]] = {}
        self.delivery_deadlines: dict[str | int, service_forward_delivery.DeliveryDeadline] = {}
        self._peer_health = service_forward_delivery.PeerHealth()
        self.abandoned: set[str | int] = set()
        self.startup_messages: list[tuple[dict, bool]] | None = None
        self.discovery: StartupDiscovery | None = None
        self._discovery_initialized = False
        self._discovery_listed = False
        self.local_replies: set[str | int] = set()
        self._flushing = False
        self._send_lock = threading.Lock()
        self._output_lock = threading.Lock()
        self._stdin = os.dup(0)
        self.diagnostics = ForwardDiagnostics(caller)
        self.reader = threading.Thread(target=self._read_input, daemon=True)
        self.watchdog = threading.Thread(target=self._watch, daemon=True)

    def output(self, message: dict) -> None:
        with self._output_lock:
            self._write_output(message)

    @staticmethod
    def _write_output(message: dict) -> None:
        frame = memoryview(json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
        # pyfltr: allow-comment パイプ待ちのデーモンスレッドに、終了処理が必要とするstdoutのバッファロックを持たせない。
        while frame:
            written = os.write(1, frame)
            if not written:
                raise OSError("MCP応答をstdoutに書き込めません")
            frame = frame[written:]

    def _watch(self) -> None:
        """接続先世代が停止・凍結した間の要求を、無期限に待たせず配送未確定として返す。

        2026-11-17、接続先の旧世代が停止した間のshow・killがMCP応答を返さず、呼出側が待ち続けた。
        pyfltr: allow-comment
        """
        while True:
            try:
                if not self._watch_once():
                    return
            except Exception as error:  # noqa: BLE001  # watchdogの失敗を診断へ記録する
                self.diagnostics.record("watchdog_failed", error)

    def _watch_once(self) -> bool:
        with self.condition:
            pause = min(
                [
                    _STALL_SECONDS / 2,
                    *(at + START_WAIT_SECONDS - time.monotonic() for at, _error in self._start_stalls.values()),
                ]
            )
            self.condition.wait(max(pause, 0.0))
            if self.closed or self.input_closed:
                return False
            now = time.monotonic()
            stale = [
                key
                for key, sent in self.sent_at.items()
                if now - sent >= _STALL_SECONDS
                and ((deadline := self.delivery_deadlines.get(key)) is None or now >= deadline.probe_at)
            ]
            target, peer, health = self.target, self.peer, self._peer_health
            overdue = {key: error for key, (at, error) in self._start_stalls.items() if now - at >= START_WAIT_SECONDS}
        if not stale or target is None:
            return True
        # 生存確認だけが通り続けても、応答のない`start`を期限より長く待たせない。  pyfltr: allow-comment
        for identifier, reason in overdue.items():
            self._abandon([identifier], target, reason, START_WAIT_SECONDS)
        started_at = time.monotonic()
        error = _probe(target)
        if peer is not None:
            health.observe(started_at, error is None)
        if error is None:
            return True
        with self.condition:
            if self.peer is not peer or self._peer_health is not health:
                return True
            expired = [(key, item) for key, item in self.delivery_deadlines.items() if item.at <= time.monotonic()]
            abandoned = []
            for key in stale:
                if key not in self.pending or key in self.delivery_deadlines:
                    continue
                if self._pending_tool_calls.get(key, ("",))[0] == "start":
                    self._start_stalls.setdefault(key, (time.monotonic(), error))
                else:
                    abandoned.append(key)
        for identifier, deadline in expired:
            self._expire_delivery(identifier, deadline)
        self._abandon(abandoned, target, error, _STALL_SECONDS)
        return True

    def _abandon(
        self, identifiers: list[str | int], target: service_types.GenerationTarget, error: str, waited_seconds: float
    ) -> None:
        with self.condition:
            requests = [
                (key, self.pending.pop(key), self._pending_tool_calls.pop(key, (None, False, None, None, None)))
                for key in identifiers
                if key in self.pending
            ]
            for identifier, _method, _tool_info in requests:
                self.sent_at.pop(identifier, None)
                self._start_stalls.pop(identifier, None)
                self._pending_initialization.pop(identifier, None)
                self.abandoned.add(identifier)
        for identifier, method, (tool_name, has_start_observation, delivery_id, session_id, _fingerprint) in requests:
            self.output(
                service_forward_delivery.stalled_response(
                    identifier,
                    method,
                    target,
                    error,
                    waited_seconds,
                    tool_name=tool_name,
                    has_start_observation=has_start_observation,
                    delivery_id=delivery_id,
                    session_id=session_id,
                )
            )

    def _expire_delivery(self, identifier: str | int, deadline: service_forward_delivery.DeliveryDeadline) -> None:
        with self.condition:
            if (
                self.closed
                or self.input_closed
                or self.peer is None
                or self.delivery_deadlines.get(identifier) is not deadline
                or not deadline.requires_fallback()
            ):
                return
            self.delivery_deadlines.pop(identifier)
            self.pending.pop(identifier, None)
            tool_info = self._pending_tool_calls.pop(identifier, None)
            self.sent_at.pop(identifier, None)
            self.abandoned.add(identifier)
        delivery_id = tool_info[2] if tool_info is not None else None
        session_id = tool_info[3] if tool_info is not None else None
        self.output(service_forward_delivery.uncertain_reply(identifier, delivery_id=delivery_id, session_id=session_id))

    def _clear_delivery_deadlines(self) -> None:
        for deadline in self.delivery_deadlines.values():
            deadline.cancel()
        self.delivery_deadlines.clear()

    def take_unresolved(self) -> tuple[tuple[str | int, str], ...]:
        with self.condition:
            unresolved = tuple(self.pending.items())
            self.pending.clear()
            self._pending_tool_calls.clear()
            self.condition.notify_all()
            self.sent_at.clear()
            self._start_stalls.clear()
            self._clear_delivery_deadlines()
            self.abandoned.clear()
            self.local_replies.clear()
            return unresolved

    def _read_input(self) -> None:
        buffered = b""
        try:
            while chunk := os.read(self._stdin, 65536):
                buffered += chunk
                while b"\n" in buffered:
                    line, buffered = buffered.split(b"\n", 1)
                    self._handle_line(line)
                    if self.closed:
                        return
            if buffered.strip():
                raise ValueError("MCPの最終メッセージが改行で終了していません")
        except Exception as error:  # noqa: BLE001  # 入力ループの境界。失敗を保持して後始末へ渡す
            self.failure = error
        finally:
            with self.condition:
                if (
                    self.failure is None
                    and self.startup_messages
                    and all(replied and message.get("method") == "initialize" for message, replied in self.startup_messages)
                ):
                    self.startup_messages.clear()
                self.condition.wait_for(lambda: self.closed or (not self.startup_messages and not self._flushing))
                # pyfltr: allow-comment 入力の終端でも応答先は開いている。ローカルで返答済みなら管理側の応答だけを受け取る。
                if (
                    self.failure is None
                    and (self.pending or self._pending_initialization)
                    and not self.condition.wait_for(
                        lambda: self.closed or not (self.pending or self._pending_initialization), timeout=_STALL_SECONDS
                    )
                ):
                    self.failure = TimeoutError("入力終了後に管理サービスからの応答が届きませんでした")
                self.input_closed = True
                peer = self.peer
                self.peer = None
                self.condition.notify_all()
            if peer is not None:
                service_transport.disconnect(peer)

    def _handle_line(self, line: bytes) -> None:
        """1行のMCPメッセージを処理する。処理中の例外はエラー応答に替え、読み取りを続ける。  pyfltr: allow-comment"""
        if not line.strip():
            return
        try:
            message = json.loads(line)
        except ValueError as error:
            self.diagnostics.record("request_failed", error, reason="parse")
            self.output(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"MCPメッセージをJSONとして解釈できません: {error}"},
                }
            )
            return
        if not isinstance(message, dict):
            self.output(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "MCPメッセージはJSON objectで指定する"}}
            )
            return
        try:
            self._dispatch(message)
        except Exception as error:  # noqa: BLE001  # 要求ごとの失敗を応答へ変換する
            self._fail_request(message, error)

    def _fail_request(self, message: dict, error: Exception, *, sent: bool = False) -> None:
        identifier = message.get("id")
        method = message.get("method")
        self.diagnostics.record("request_failed", error, method=method, request_id=identifier)
        if not isinstance(identifier, (str, int)) or isinstance(identifier, bool):
            return
        with self.condition:
            if self.startup_messages is not None:
                self.startup_messages = [(queued, done) for queued, done in self.startup_messages if queued is not message]
            self._forget_request(identifier, sent=sent)
        self.output(request_failure(identifier, method, error, sent=sent))

    def _forget_request(self, identifier: str | int, *, sent: bool) -> None:
        # pyfltr: allow-comment 配送済みなら二重に届けず、未配送なら再送できるように、本文と配送IDの対応は保つ。
        if self.pending.pop(identifier, None) is not None and sent:
            self.abandoned.add(identifier)
        self._pending_tool_calls.pop(identifier, None)
        self.sent_at.pop(identifier, None)
        self._start_stalls.pop(identifier, None)
        self._pending_initialization.pop(identifier, None)
        if (deadline := self.delivery_deadlines.pop(identifier, None)) is not None:
            deadline.cancel()
        self.condition.notify_all()

    def _dispatch(self, message: dict) -> None:
        """ホストのメッセージを、準備中はローカルの交換へ、準備後は管理サービスへ渡す。  pyfltr: allow-comment

        準備中の`server/discover`を準備完了まで保留しないのは、起動待ちがホストの待機期限を超えると、
        旧方式で初期化した後に新方式の応答が届き、同じ接続の`tools/list`と`tools/call`が`-32602`で失敗するためである
        （20261130-173301-001と同じ型。2026-12-07の対照では、保留する版で管理サービスを新規に起動すると、
        ホストは約3秒で待機を打ち切って旧方式へ移った）。
        `-32601`で旧方式へ退避させて増えるのは1往復（数ミリ秒）だけで、稼働済みの条件では起動から初回のツール取得まで
        旧方式0.56〜0.74秒、新方式0.60〜0.73秒（各2回）と差がなかった。
        同じ日にClaude Code 2.1.337の通常起動を記録した6回は、すべて旧方式で始まった。
        準備中に新方式で応答するか保留する変更は、準備に時間がかかる起動で退避後に新方式の応答が届かないことと、
        `server/discover`を送らない従来ホストで初期化とツール取得が保たれることを示してから行う。
        """
        method = message.get("method")
        params = message.get("params")
        if method == "tools/call" and isinstance(params, dict) and params.get("name") == "send_message":
            with contextlib.suppress(OSError, ValueError):
                print(
                    f"MCP send_messageを標準入力で受信: connection_id={self.caller.connection_id}", file=sys.stderr, flush=True
                )
        send_now = False
        with self.condition:
            if self.closed:
                return
            discovery = None
            unsupported = (
                self.startup_messages is not None and method == "server/discover" and type(message.get("id")) in (str, int)
            )
            if unsupported:
                pass
            elif self.startup_messages is not None:
                # pyfltr: allow-comment ローカル交換中に準備が終わっても、転送または失敗応答の対象から漏らさない。
                self.startup_messages.append((message, False))
                discovery = self.discovery
                local = (method in ("initialize", "tools/list") and type(message.get("id")) in (str, int)) or (
                    method == "notifications/initialized" and "id" not in message and self._discovery_initialized
                )
                if not (local and discovery is not None and discovery.start()):
                    return
            else:
                limit = self._send_wait_limit(message)
                if not self.condition.wait_for(lambda: self.closed or not self._flushing, timeout=limit):
                    raise TimeoutError(f"起動時の保留送信の完了待ちが{limit:.0f}秒で時間切れになりました")
                if self.closed:
                    return
                send_now = True
        if send_now:
            self._send(message)
            return
        if unsupported:
            # pyfltr: allow-comment 準備中のローカル応答は旧時代のinitializeだけなので、discoverも旧時代の接続として拒否する。
            self.output({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Method not found"}})
            return
        assert discovery is not None
        response = discovery.exchange(message)
        if not response:
            return
        # pyfltr: allow-comment 確定したローカル応答を通知や失敗応答より先に出力する。
        with self._output_lock:
            with self.condition:
                if self.closed or self.startup_messages is None:
                    return
                if method == "initialize" and "result" in response:
                    self._discovery_initialized = True
                    self.startup_messages[-1] = (message, True)
                else:
                    self.startup_messages.pop()
                    if method == "tools/list":
                        self._discovery_listed = True
            self._write_output(response)

    def _send(self, message: dict, *, already_replied: bool = False) -> None:
        # pyfltr: allow-comment 送信が止まっても受信側は期限と応答を確定できる。書き込みの直列化は状態ロックから分ける。
        with self.condition:
            peer = self._prepare_send(message, already_replied)
        if peer is None:
            return
        with self._send_lock:
            with self.condition:
                if self.closed or (
                    self.peer is not peer
                    and not (self._draining_peer is peer and message.get("method") == "notifications/cancelled")
                ):
                    return
            try:
                service_transport.send(peer, message)
            except OSError:
                with self.condition:
                    if self.peer is peer:
                        self.peer = None

    @staticmethod
    def _send_wait_limit(message: dict) -> float:
        timeout = service_forward_delivery.wait_seconds(message)
        return max(_STALL_SECONDS, timeout) if timeout is not None else _STALL_SECONDS

    def _prepare_send(self, message: dict, already_replied: bool) -> Any:
        if message.get("method") == "notifications/cancelled" and "id" not in message:
            params = message.get("params")
            if isinstance(params, dict) and type(identifier := params.get("requestId")) in (str, int):
                self._forget_request(identifier, sent=True)
                # pyfltr: allow-comment 切替先には元の要求がない。ほかの取り消しの入力も接続待ちで止めない。
                return self.peer if self.peer is not None else self._draining_peer
        limit = self._send_wait_limit(message)
        if not self.condition.wait_for(lambda: self.peer is not None or self.closed, timeout=limit):
            raise TimeoutError(f"接続先の管理サービスへの送信待ちが{limit:.0f}秒で時間切れになりました")
        if self.closed:
            return None
        method = message.get("method")
        if method == "initialize" and "id" in message:
            self._pending_initialization[message["id"]] = message
        elif method == "notifications/initialized":
            self.initialized = True
        if isinstance(method, str) and "id" in message:
            if already_replied:
                self.local_replies.add(message["id"])
            else:
                self.pending[message["id"]] = method
                params = message.get("params")
                if method == "tools/call" and isinstance(params, dict) and isinstance(tool_name := params.get("name"), str):
                    arguments = params.get("arguments")
                    has_observation = (
                        tool_name == "start"
                        and isinstance(arguments, dict)
                        and isinstance(arguments.get("start_observation"), str)
                        and bool(arguments["start_observation"].strip())
                    )
                    delivery_id: str | None = None
                    session_id: str | None = None
                    fingerprint: str | None = None
                    if tool_name == "send_message" and isinstance(arguments, dict):
                        raw_session_id = arguments.get("session_id")
                        if isinstance(raw_session_id, str) and raw_session_id:
                            session_id = raw_session_id
                        fingerprint = service_forward_delivery.send_message_fingerprint(arguments)
                        raw_delivery_id = arguments.get("delivery_id")
                        if isinstance(raw_delivery_id, str) and raw_delivery_id:
                            delivery_id = raw_delivery_id
                        else:
                            delivery_id = (
                                self._pending_send_deliveries.get(fingerprint) if fingerprint is not None else None
                            ) or f"fwd-{uuid.uuid4().hex}"
                            arguments["delivery_id"] = delivery_id
                        if fingerprint is not None:
                            self._pending_send_deliveries.pop(fingerprint, None)
                            self._pending_send_deliveries[fingerprint] = delivery_id
                            if len(self._pending_send_deliveries) > 128:
                                oldest = next(iter(self._pending_send_deliveries))
                                self._pending_send_deliveries.pop(oldest, None)
                    self._pending_tool_calls[message["id"]] = (
                        tool_name,
                        has_observation,
                        delivery_id,
                        session_id,
                        fingerprint,
                    )
                self.sent_at[message["id"]] = time.monotonic()
                if self.target is not None and (timeout := service_forward_delivery.wait_seconds(message)) is not None:
                    identifier = message["id"]
                    deadline = service_forward_delivery.DeliveryDeadline(
                        identifier, timeout, self.target, PROBE_SECONDS, self._peer_health, self._expire_delivery
                    )
                    self.delivery_deadlines[identifier] = deadline
                    deadline.start()
        return self.peer

    def _flush_startup(self, messages: list[tuple[dict, bool]]) -> None:
        try:
            for message, already_replied in messages:
                try:
                    self._send(message, already_replied=already_replied)
                except Exception as error:  # noqa: BLE001  # 要求ごとの失敗を応答へ変換する
                    self._fail_request(message, error)
        finally:
            with self.condition:
                self._flushing = False
                self.condition.notify_all()

    def fail_startup(self) -> None:
        with self.condition:
            startup = self.startup_messages
            self.startup_messages = None
        if startup is None:
            return
        with self._output_lock:
            for message, already_replied in startup:
                if not already_replied and "id" in message and isinstance(method := message.get("method"), str):
                    self._write_output(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "error": {
                                "code": -32000,
                                "message": f"管理サービスの準備に失敗したため、{method} は未送信です。実行していません。",
                            },
                        }
                    )

    def attach(self, peer: Any) -> bool:
        try:
            service_transport.send(
                peer,
                service_wire.hello(
                    dict(self.caller.environment),
                    str(self.caller.cwd),
                    self.caller.connection_id,
                    self.caller.parent_settings,
                ),
            )
            ready = peer.poll(30) and service_transport.receive(peer) == service_wire.READY
        except (EOFError, ConnectionError) as error:
            raise HandshakeInterrupted("管理サービスの接続準備中に切断されました") from error
        if not ready:
            raise RuntimeError("管理サービスの接続準備が不正です")
        with self.condition:
            startup = self.startup_messages
            self.startup_messages = None
            listed_locally = startup is not None and self._discovery_listed
            if startup is not None:
                self._flushing = bool(startup)
            if self.discovery is not None:
                self.discovery.stop_discovery()
                self.discovery = None
        reinitialized = self.initialize is not None
        if self.initialize is not None:
            message = {**self.initialize, "id": "reconnect-" + uuid.uuid4().hex}
            service_transport.send(peer, message)
            if not peer.poll(30):
                raise TimeoutError("接続切替先のMCP初期化が未完了です")
            response = service_transport.receive(peer)
            if response.get("id") != message["id"] or "error" in response:
                raise RuntimeError("接続切替先のMCP初期化に失敗しました")
            if self.initialized:
                service_transport.send(peer, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        with self.condition:
            if self.input_closed:
                return False
            self.peer = peer
            if startup:
                # pyfltr: allow-comment 送信が完了する前でも応答を読み取れるよう、保留分は受信ループと並行して送る。
                threading.Thread(target=self._flush_startup, args=(startup,), daemon=True).start()
            self.condition.notify_all()
        if reinitialized or listed_locally:
            self._notify_tools_changed()
        return True

    def _notify_tools_changed(self) -> None:
        self.output({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    def receive(self, peer: Any) -> None:
        redirected = False
        while True:
            if redirected:
                # pyfltr: allow-comment 応答のない取り消しでも旧接続を抜ける。通常の接続ではポーリングしない。
                with self.condition:
                    if not self.pending and not self._pending_initialization:
                        return
                if not peer.poll(0.1):
                    continue
            message = service_transport.receive(peer)
            if service_wire.kind(message) == service_wire.REDIRECT:
                with self.condition:
                    self.peer = None
                    self._draining_peer = peer
                    redirected = True
                    self.condition.notify_all()
                with self._send_lock:
                    service_transport.send(peer, service_wire.REDIRECT_ACK)
                continue
            if "method" not in message and "id" in message:
                with self.condition:
                    self.pending.pop(message["id"], None)
                    tool_info = self._pending_tool_calls.pop(message["id"], None)
                    self.sent_at.pop(message["id"], None)
                    self._start_stalls.pop(message["id"], None)
                    self.progress += 1
                    initialize = self._pending_initialization.pop(message["id"], None)
                    self.condition.notify_all()
                    if message["id"] in self.abandoned:
                        self.abandoned.discard(message["id"])
                        continue
                    if initialize is not None and "result" in message and "error" not in message:
                        self.initialize = initialize
                    if message["id"] in self.local_replies:
                        self.local_replies.discard(message["id"])
                        continue
                    if (deadline := self.delivery_deadlines.pop(message["id"], None)) is not None:
                        deadline.cancel()
                        if time.monotonic() >= deadline.at and deadline.requires_fallback():
                            message = service_forward_delivery.uncertain_reply(
                                message["id"],
                                delivery_id=tool_info[2] if tool_info is not None else None,
                                session_id=tool_info[3] if tool_info is not None else None,
                            )
                    if (
                        tool_info is not None
                        and tool_info[0] == "send_message"
                        and "error" not in message
                        and not (isinstance(message.get("result"), dict) and message["result"].get("isError"))
                    ):
                        fingerprint = tool_info[4]
                        if fingerprint is not None and self._pending_send_deliveries.get(fingerprint) == tool_info[2]:
                            self._pending_send_deliveries.pop(fingerprint, None)
            self.output(message)

    def detach(self, peer: Any) -> None:
        service_transport.disconnect(peer)
        with self.condition:
            self.peer = None
            self._draining_peer = None
            self._peer_health = service_forward_delivery.PeerHealth()
            self._pending_initialization.clear()
            self.condition.notify_all()

    def close(self) -> None:
        with self.condition:
            if self.closed:
                return
            self.closed = True
            self._clear_delivery_deadlines()
            if self.discovery is not None:
                self.discovery.stop_discovery()
                self.discovery = None
            peer = self.peer
            self.peer = None
            self.condition.notify_all()
        if peer is not None:
            service_transport.disconnect(peer)
        os.close(self._stdin)
        if self.input_closed:
            self.reader.join(timeout=5)
