from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from agent_toolkit._agents_server import service_rpc, service_types
from agent_toolkit._common.next_action import with_next_action

DEFAULT_SEND_MESSAGE_TIMEOUT = 270.0
"""`send_message`の`timeout`の既定値（秒）。依存の無い転送側も使うため本モジュールが持つ。  pyfltr: allow-comment"""

_SEND_FINGERPRINT_KEYS = (
    "session_id",
    "prompt",
    "message",
    "instruction",
    "extra_params",
    "supplement",
    "contract_changes",
    "new_assignment",
)


def send_message_fingerprint(arguments: Mapping[str, Any]) -> str | None:
    session_id = arguments.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    canonical = {key: arguments.get(key) for key in _SEND_FINGERPRINT_KEYS if arguments.get(key) is not None}
    if "message" in canonical and "prompt" not in canonical:
        canonical["prompt"] = canonical.pop("message")
    payload = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def send_message_uncertain_action(delivery_id: str | None = None, session_id: str | None = None) -> str:
    target = session_id or "<session_id>"
    if delivery_id:
        show_cmd = f"`atk agents show {target} --delivery-id {delivery_id}`"
        return (
            f"応答が再開したら{show_cmd}で配送結果"
            "（`accepted`・`not_delivered`・`reserved`・`unconfirmed`）を確かめてください。"
            "届いていなければ（`not_delivered`）、同じ宛先・本文に"
            f"`delivery_id: {delivery_id}`を付けて`send_message`を出し直してください"
            "（同じ配送IDなら、届いていた場合も二重には配送されません）。"
            "手順は`agent-toolkit:delegate/references/wait.md`「追送の配送が未確定の場合」を参照してください。"
        )
    return (
        "同じ本文をすぐに再送せず、`show`で対象の状態を、必要に応じて`atk agents wait`で結果を確認する。"
        "未配送と確かめられた場合だけ`send_message`を再送する"
    )


def uncertain_reply(
    identifier: str | int,
    *,
    delivery_id: str | None = None,
    session_id: str | None = None,
) -> dict:
    detail = f"（delivery_id={delivery_id}）" if delivery_id else ""
    message = f"send_messageの応答が待機期限までに戻らず、配送は未確定です{detail}。"
    next_action = send_message_uncertain_action(delivery_id, session_id)
    data: dict[str, Any] = {"next_action": next_action}
    if delivery_id:
        data["delivery_id"] = delivery_id
    if session_id:
        data["session_id"] = session_id
    return {
        "jsonrpc": "2.0",
        "id": identifier,
        "error": {
            "code": -32000,
            "message": with_next_action(message, next_action),
            "data": data,
        },
    }


def stalled_response(
    identifier: str | int,
    method: str,
    target: Mapping[str, object],
    error: str,
    stall_seconds: float,
    *,
    tool_name: str | None = None,
    has_start_observation: bool = False,
    delivery_id: str | None = None,
    session_id: str | None = None,
) -> dict:
    label = f"{method}({tool_name})" if method == "tools/call" and tool_name else method
    detail = f"（delivery_id={delivery_id}）" if tool_name == "send_message" and delivery_id else ""
    message = (
        f"{label}の応答が{stall_seconds:g}秒以上無く、接続先の管理サービス（generation={target.get('generation')}; "
        f"process={target.get('process')}）が生存確認に応答しません（{error}）。配送と実行は未確定です{detail}。"
    )
    if tool_name == "start":
        message = (
            f"{label}の応答が、接続先の管理サービス（generation={target.get('generation')}; process={target.get('process')}）の"
            f"生存確認の失敗（{error}）から{stall_seconds:g}秒待っても届きません。配送と実行は未確定です。"
        )
    recovery_tail = (
        "上記processの接続先世代が停止・無応答かをOSのプロセス一覧（Linuxは`ps -o pid,stat,etime -p <pid>`）で確かめ、"
        "応答しないままならそのプロセスを処置してください。"
        "このプロセスは自身のMCP接続の中継先です。"
        "旧世代（`list`の`server_generations`で`current: false`）なら、処置後は現行世代へ自動で接続し直します。"
        "現行世代なら処置するとこのMCP接続も終了し、ホストでの再接続（Claude Codeでは`/mcp`）が必要になります"
    )
    if tool_name == "send_message":
        next_action = send_message_uncertain_action(delivery_id, session_id)
    elif tool_name == "start" and has_start_observation:
        next_action = (
            "同じ入力の`start`を出し直してください。先の要求で担当が起動済みか起動中でも同じ`session_id`が返り、"
            f"二重に起動されません。{recovery_tail}"
        )
    elif tool_name == "start":
        next_action = (
            "二重起動を防ぐため同じ`start`は再送しないでください。応答が再開したら`atk agents list`で"
            f"担当が起動済みか確認してから操作してください。{recovery_tail}"
        )
    elif tool_name in {"kill", "stop"}:
        next_action = (
            f"同じ`session_id`へ`{tool_name}`を出し直して状態を確定してください"
            f"（終了済み・中断済みでも安全に結果を確認できます）。{recovery_tail}"
        )
    else:
        next_action = (
            "二重実行を防ぐため同じ要求は再送しないでください。上記processの接続先世代が停止・無応答かをOSのプロセス一覧"
            "（Linuxは`ps -o pid,stat,etime -p <pid>`）で確かめ、応答が再開すれば`atk agents show <session_id>`で"
            "対象sessionの状態を確認してください。応答しないままならそのプロセスを処置してください。"
            "このプロセスは自身のMCP接続の中継先です。"
            "旧世代（`list`の`server_generations`で`current: false`）なら、処置後は現行世代へ自動で接続し直します。"
            "現行世代なら処置するとこのMCP接続も終了し、ホストでの再接続（Claude Codeでは`/mcp`）が必要になります"
        )
    data: dict[str, Any] = {"next_action": next_action}
    if tool_name == "send_message":
        if delivery_id:
            data["delivery_id"] = delivery_id
        if session_id:
            data["session_id"] = session_id
    return {
        "jsonrpc": "2.0",
        "id": identifier,
        "error": {"code": -32000, "message": with_next_action(message, next_action), "data": data},
    }


def wait_seconds(message: dict) -> float | None:
    params = message.get("params")
    if message.get("method") != "tools/call" or not isinstance(params, dict) or params.get("name") != "send_message":
        return None
    arguments = params.get("arguments")
    if not isinstance(arguments, dict):
        return None
    value = arguments.get("timeout", DEFAULT_SEND_MESSAGE_TIMEOUT)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        timeout = float(value)
    except OverflowError:
        return None
    return min(timeout, threading.TIMEOUT_MAX) if math.isfinite(timeout) and timeout > 0 else None


def probe(target: service_types.Endpoint, budget: float) -> str | None:
    outcome: list[str | None] = []

    def run() -> None:
        try:
            service_rpc.request_sync(target, "ping", {}, timeout=budget)
        except RuntimeError, ValueError:
            outcome.append(None)
        except Exception as error:  # noqa: BLE001  # 死活確認の失敗を文字列へ変換して返す
            outcome.append(f"{type(error).__name__}: {error}")
        else:
            outcome.append(None)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(budget + 5)
    return outcome[0] if outcome else f"TimeoutError: {budget + 5}秒以内に接続できません"


class PeerHealth:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: tuple[float, bool] | None = None

    def observe(self, started_at: float, answered: bool) -> None:
        # pyfltr: allow-comment 古いpingの遅着は、後から始めたpingで確認した接続状態を上書きしない。
        with self._lock:
            if self._latest is None or started_at > self._latest[0]:
                self._latest = started_at, answered

    def latest_since(self, started_at: float) -> bool | None:
        with self._lock:
            if self._latest is None or self._latest[0] < started_at:
                return None
            return self._latest[1]


class DeliveryDeadline:
    def __init__(
        self,
        identifier: str | int,
        timeout: float,
        target: service_types.Endpoint,
        probe_seconds: float,
        health: PeerHealth,
        expire: Callable[[str | int, DeliveryDeadline], None],
    ) -> None:
        self._sent_at = time.monotonic()
        self.at = self._sent_at + timeout
        self._health = health
        self._probe_lock = threading.Lock()
        self._probe_started_at: float | None = None
        budget = min(timeout / 2, probe_seconds)
        self.probe_at = self.at - budget
        self._probe = threading.Timer(timeout - budget, self._check_service, (target,))
        self._probe.daemon = True
        self.timer = threading.Timer(timeout, expire, (identifier, self))
        self.timer.daemon = True

    def start(self) -> None:
        self._probe.start()
        self.timer.start()

    def cancel(self) -> None:
        self._probe.cancel()
        self.timer.cancel()

    def requires_fallback(self) -> bool:
        # pyfltr: allow-comment 専用pingが未応答でも、前のping成功を現在の生存証拠に戻さない。
        with self._probe_lock:
            started_at = self._probe_started_at
            answered = self._health.latest_since(self._sent_at if started_at is None else started_at)
        if answered is None:
            return started_at is not None
        return not answered

    def _check_service(self, target: service_types.Endpoint) -> None:
        with self._probe_lock:
            started_at = time.monotonic()
            remaining = self.at - started_at
            if remaining <= 0:
                return
            self._probe_started_at = started_at
        try:
            service_rpc.request_sync(target, "ping", {}, timeout=remaining)
        except RuntimeError, ValueError:
            # pyfltr: allow-comment 内部操作のエラー応答も管理サービスが応答できる証拠になる。
            pass
        except Exception:  # noqa: BLE001  # 死活確認の失敗は不成立として記録する
            # pyfltr: allow-comment 受信経路の失敗では死活確認が成立しない。追送の判定は期限側に任せる。
            self._health.observe(started_at, False)
            return
        if time.monotonic() < self.at:
            self._health.observe(started_at, True)
