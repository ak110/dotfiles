from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from typing import Any

from agent_toolkit._agents_server import service_rpc
from agent_toolkit._common.next_action import with_next_action

DEFAULT_SEND_MESSAGE_TIMEOUT = 270.0
"""`send_message`の`timeout`の既定値（秒）。依存の無い転送側も使うため本モジュールが持つ。  pyfltr: allow-comment"""

SEND_MESSAGE_UNCERTAIN_ACTION = (
    "同じ指示は再送しないでください。`atk agents show <session_id>`で宛先・所有・稼働状態を確かめてください。"
    "読取権限のある受信側のセッション記録で、宛先・元の送信時刻・本文を照合してください。"
    'Codexは`input_text`の最初の `<atk-auto source="agents-server" kind="delivery">` から最後の `</atk-auto>` までを使います。'
    "定型指示は `instruction` 単体と比べず、元の `extra_params` や補足も含めて配送本文を照合してください。"
    "組み立て方は `agent-toolkit:delegate/SKILL.md` の"
    "「追送の配送が未確定の場合」を参照してください。"
    "一致が一意なら到着の証拠ですが、既読の証拠ではありません。"
    "ブロック外の引用・部分一致、区別できない同文の複数送信、記録がない場合、`running`だけの場合は不明のままにしてください。"
)


def uncertain_reply(identifier: str | int) -> dict:
    message = "send_messageの応答が待機期限までに戻らず、配送は未確定です。"
    return {
        "jsonrpc": "2.0",
        "id": identifier,
        "error": {
            "code": -32000,
            "message": with_next_action(message, SEND_MESSAGE_UNCERTAIN_ACTION),
            "data": {"next_action": SEND_MESSAGE_UNCERTAIN_ACTION},
        },
    }


def stalled_response(
    identifier: str | int,
    method: str,
    target: dict,
    error: str,
    stall_seconds: float,
    *,
    tool_name: str | None = None,
    has_start_observation: bool = False,
) -> dict:
    label = f"{method}({tool_name})" if method == "tools/call" and tool_name else method
    message = (
        f"{label}の応答が{stall_seconds:g}秒以上無く、接続先の管理サービス（generation={target.get('generation')}; "
        f"process={target.get('process')}）が生存確認に応答しません（{error}）。配送と実行は未確定です。"
    )
    recovery_tail = (
        "上記processの接続先世代が停止・無応答かをOSのプロセス一覧（Linuxは`ps -o pid,stat,etime -p <pid>`）で確かめ、"
        "応答しないままならそのプロセスを処置してください。"
        "このプロセスは自身のMCP接続の中継先です。"
        "旧世代（`list`の`server_generations`で`current: false`）なら、処置後は現行世代へ自動で接続し直します。"
        "現行世代なら処置するとこのMCP接続も終了し、ホストでの再接続（Claude Codeでは`/mcp`）が必要になります"
    )
    if tool_name == "send_message":
        next_action = SEND_MESSAGE_UNCERTAIN_ACTION
    elif tool_name == "start" and has_start_observation:
        next_action = (
            "同じ入力の`start`を出し直してください。先の要求で担当が起動済みか起動中でも同じ`session_id`が返り、"
            f"二重に起動されません。{recovery_tail}"
        )
    elif tool_name == "start":
        next_action = (
            "同じ`start`は再送しないでください。応答が再開したら`atk agents list`で"
            f"担当が起動済みか確認してから操作してください。{recovery_tail}"
        )
    elif tool_name in {"kill", "stop"}:
        next_action = (
            f"同じ`session_id`へ`{tool_name}`を出し直して状態を確定してください"
            f"（終了済み・中断済みでも安全に結果を確認できます）。{recovery_tail}"
        )
    else:
        next_action = (
            "同じ要求は再送しないでください。上記processの接続先世代が停止・無応答かをOSのプロセス一覧"
            "（Linuxは`ps -o pid,stat,etime -p <pid>`）で確かめ、応答が再開すれば`atk agents show <session_id>`で"
            "対象sessionの状態を確認してください。応答しないままならそのプロセスを処置してください。"
            "このプロセスは自身のMCP接続の中継先です。"
            "旧世代（`list`の`server_generations`で`current: false`）なら、処置後は現行世代へ自動で接続し直します。"
            "現行世代なら処置するとこのMCP接続も終了し、ホストでの再接続（Claude Codeでは`/mcp`）が必要になります"
        )
    return {
        "jsonrpc": "2.0",
        "id": identifier,
        "error": {"code": -32000, "message": with_next_action(message, next_action), "data": {"next_action": next_action}},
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


def probe(target: dict, budget: float) -> str | None:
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
        target: dict[str, Any],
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

    def _check_service(self, target: dict[str, Any]) -> None:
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
