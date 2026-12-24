"""MCPと会話内mod間の期限付きリクエスト。"""

from __future__ import annotations

import json
import pathlib
import re
import sys
import time
import uuid
from collections.abc import Callable
from typing import Any, Literal, TypedDict
lazy import argparse
lazy import asyncio

if __package__ in {None, ""}:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from agent_toolkit._common import host_homes
from agent_toolkit._common.atomic_file import atomic_write

type RequestKind = Literal["ui-request", "ui-response"]


class _HookRequest(TypedDict):
    id: str
    operation: str
    input: dict[str, Any]
    expires: float
    detached: bool
    created: str


class _Receipt(TypedDict):
    id: str
    collected: Literal[True]
    expires: float


def state_path(session_id: str, kind: RequestKind) -> pathlib.Path:
    if re.fullmatch(r"[A-Za-z0-9_-]+", session_id) is None:
        raise ValueError("会話IDが不正")
    if kind not in {"ui-request", "ui-response"}:
        raise ValueError("リクエスト種別が不正")

    # 終了目印など過去の会話のファイルをmodのポーリングの列挙から外すため、固定64個へ分ける。  pyfltr: allow-comment
    shard = f"{sum(map(ord, session_id)) % 64:02x}"
    return host_homes.claude_config_dir() / "agent-toolkit-function-hooks" / "ui-requests" / shard / f"{kind}-{session_id}.txt"


def request_path(session_id: str, kind: RequestKind, identifier: str) -> pathlib.Path:
    if re.fullmatch(r"[a-f0-9]{32}", identifier) is None:
        raise ValueError("リクエストIDが不正")
    base = state_path(session_id, kind)
    return base.with_name(f"{base.stem}-{identifier}.txt")


def _discard(path: pathlib.Path) -> bool:
    """使い終えたファイルを消し、残っていないかを返す。  pyfltr: allow-comment

    Windowsでは、並列のhookやmodが開いているファイルを消せない。
    後始末の失敗で呼び出し元の記録や受け取った応答を失わないよう、残して次へ進む。
    残ったファイルは、次の`cleanup`か、14日を過ぎたファイルの掃引が消す。
    """
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def cleanup(session_id: str) -> bool:
    """期限切れと、応答済みの非同期観測だけを回収し、消せずに残ったファイルがないかを返す。  pyfltr: allow-comment"""

    if re.fullmatch(r"[A-Za-z0-9_-]+", session_id) is None:
        return True
    complete = True
    base = state_path(session_id, "ui-request")
    for path in base.parent.glob(f"{base.stem}-*.txt"):
        identifier = path.name[len(base.stem) + 1 : -4]
        if re.fullmatch(r"[a-f0-9]{32}", identifier) is None:
            continue
        try:
            pending = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except OSError:
            complete = False
            continue
        if not isinstance(pending, dict) or pending.get("id") != identifier:
            continue
        response = request_path(session_id, "ui-response", pending["id"])
        if pending["expires"] > time.time() and not (pending.get("detached") and response.exists()):
            continue
        # 応答を先に消すと、残った要求が応答待ちに戻るため、要求を消せた時だけ応答を消す。 pyfltr: allow-comment
        complete = _discard(path) and _discard(response) and complete
    response_base = state_path(session_id, "ui-response")
    for path in response_base.parent.glob(f"{response_base.stem}-*.txt"):
        identifier = path.name[len(response_base.stem) + 1 : -4]
        if re.fullmatch(r"[a-f0-9]{32}", identifier) is None:
            continue
        try:
            response = json.loads(path.read_text(encoding="utf-8"))
            expired = response.get("expires", path.stat().st_mtime + 120) <= time.time()
        except FileNotFoundError, json.JSONDecodeError:
            continue
        except OSError:
            complete = False
            continue
        if expired:
            complete = _discard(path) and complete
    return complete


def enqueue(
    session_id: str,
    operation: str,
    inputs: dict[str, Any],
    *,
    timeout: float = 120,
    detached: bool = True,
) -> tuple[str, float]:
    cleanup(session_id)
    identifier = uuid.uuid4().hex
    expires = time.time() + timeout
    packet: _HookRequest = {
        "id": identifier,
        "operation": operation,
        "input": inputs,
        "expires": expires,
        "detached": detached,
        "created": str(time.monotonic_ns()),
    }
    atomic_write(request_path(session_id, "ui-request", identifier), json.dumps(packet))
    return identifier, expires


class HookRequestRejected(ValueError):
    def __init__(self, reason: str, *, resend: bool = False, not_delivered: bool = False) -> None:
        super().__init__(reason)
        self.resend = resend
        self.not_delivered = not_delivered or resend


async def request(session_id: str, operation: str, inputs: dict[str, Any], *, timeout: float = 10) -> dict[str, Any]:
    if operation == "apply_runtime_changes":
        inputs = {**inputs, "receiptProtocol": 1}
    identifier, expires = enqueue(session_id, operation, inputs, timeout=timeout, detached=False)
    source = request_path(session_id, "ui-request", identifier)
    response = request_path(session_id, "ui-response", identifier)
    collected = False
    try:
        while time.time() < expires:
            try:
                result = json.loads(response.read_text(encoding="utf-8"))
            except FileNotFoundError, json.JSONDecodeError:
                result = None
            if isinstance(result, dict) and result.get("id") == identifier:
                if result.get("ok") is not True:
                    rejected = result.get("ok") is False
                    raise HookRequestRejected(
                        str(result.get("reason", "modがリクエストを拒否した")),
                        resend=rejected and result.get("resend") is True,
                        not_delivered=rejected and result.get("notDelivered") is True,
                    )
                apply_by = result.get("applyBy")
                if operation == "apply_runtime_changes" and isinstance(apply_by, (int, float)):
                    now = time.time() * 1000
                    if now < apply_by <= now + 60_000:
                        # Modはリクエストの消失を受付回収とみなさない。 pyfltr: allow-comment
                        # 肯定応答を読んだ呼出元だけが確定する。 pyfltr: allow-comment
                        receipt: _Receipt = {"id": identifier, "collected": True, "expires": apply_by / 1000}
                        atomic_write(response, json.dumps(receipt))
                        collected = True
                return result
            await asyncio.sleep(0.1)
        raise TimeoutError("会話内modの確認応答が期限内にない。表示・予約は成功として扱わない。")
    finally:
        for path in (source,) if collected else (source, response):
            _discard(path)


def interactive_available(
    session_id: str,
    *,
    expected_version: str | None = None,
    context_check: Callable[[dict], bool] | None = None,
) -> bool:
    try:
        identifier, expires = enqueue(session_id, "interactive_available", {}, timeout=3, detached=False)
        source = request_path(session_id, "ui-request", identifier)
        response = request_path(session_id, "ui-response", identifier)
        try:
            while time.time() < expires:
                try:
                    result = json.loads(response.read_text(encoding="utf-8"))
                except FileNotFoundError, json.JSONDecodeError:
                    result = None
                if isinstance(result, dict) and result.get("id") == identifier:
                    return (
                        result.get("ok") is True
                        and result.get("interactive") is True
                        and (expected_version is None or result.get("version") == expected_version)
                        and (context_check is None or context_check(result))
                    )
                time.sleep(0.05)
            return False
        finally:
            _discard(source)
            _discard(response)
    except OSError, ValueError:
        return False


def main() -> int:
    """modが処理済み・期限切れと確認した一時リクエストを単発で回収する。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cleanup-session", required=True)
    args = parser.parse_args()
    complete = cleanup(args.cleanup_session)
    print(json.dumps({"complete": complete}))
    return 0 if complete else 1


if __name__ == "__main__":
    sys.exit(main())
