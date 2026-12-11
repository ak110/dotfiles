"""`codex_auto_reset`がONのアカウントで、Codexの週次の利用上限に届いたときにリセット権を1回使う。  pyfltr: allow-comment

消費の直前に利用枠を取り直し、週次枠がまだ上限にあるときだけ消費を送る。
同じアカウントを複数の端末が使うときの二重消費は、Codexのbackendの応答で防ぐ。
idempotencyKeyをアカウントと上限に届いた週次枠の解除時刻から決めるため、同じ枯渇へ複数の端末が送った消費は同じキーになり、
2回目以降は`alreadyRedeemed`で消費されない。
先に別の端末がリセットした後の取り直しでは上限に当たらないため消費を送らず、取り直しと消費の間に先を越されたときは
`nothingToReset`が返る。
応答の意味はCodex 0.174.0の`ConsumeAccountRateLimitResetCreditResponse`のスキーマで確かめた。
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._atk import config_resolution, usage_refresh
from agent_toolkit._common import codex_weekly

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")

type Request = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
type Outcome = Literal["reset", "alreadyRedeemed", "nothingToReset", "noCredit"]

RPC_TIMEOUT = 30.0
_KEY_NAMESPACE = uuid.UUID("6f7c1d0e-7a51-4d0b-9a49-2f3c4b8e5a10")


@dataclasses.dataclass(frozen=True)
class Result:
    """`recovered`は、取り直した週次枠が上限未満で通常の利用を拒まれていないことを示す。  pyfltr: allow-comment"""

    recovered: bool
    outcome: Outcome | None = None
    diagnostic: str = ""


def enabled() -> bool:
    return config_resolution.codex_auto_reset_enabled()


def idempotency_key(account: str, resets_at: int) -> str:
    return str(uuid.uuid5(_KEY_NAMESPACE, f"{account}:{resets_at}"))


def _weekly_reached(raw: dict[str, Any]) -> tuple[bool, codex_weekly.Weekly]:
    selected = codex_weekly.select_weekly(raw)
    return selected.window is not None and selected.window.usedPercent >= 100, selected


def _usable(raw: dict[str, Any], selected: codex_weekly.Weekly) -> bool:
    return selected.window is not None and selected.window.usedPercent < 100 and raw.get("ordinaryUsageAllowed") is not False


def _available_credit(selected: codex_weekly.Weekly) -> tuple[int, str | None]:
    credits = selected.reset_credits or {}
    count = credits.get("availableCount")
    available = count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 0
    for item in credits.get("credits") or []:
        if (
            isinstance(item, dict)
            and item.get("status") == "available"
            and item.get("resetType") == "codexRateLimits"
            and isinstance(item.get("id"), str)
            and item["id"]
        ):
            return available, item["id"]
    return available, None


async def _rpc(request: Request, method: str, params: dict[str, Any]) -> dict[str, Any]:
    async with asyncio.timeout(RPC_TIMEOUT):
        return await request(method, params)


async def _record(auth: dict[str, Any], raw: dict[str, Any]) -> None:
    account = auth.get("account")
    try:
        await run_file_operation(
            usage_refresh.record_codex,
            raw,
            account=usage_refresh.codex_account(auth),
            contract=str(account.get("planType", "")) if isinstance(account, dict) else "",
            permission_account=usage_refresh.codex_permission_account(auth),
        )
    except (OSError, ValueError) as error:
        _LOG.warning("Codexの自動リセット後の利用枠を記録できない: %s", error)


async def reset_if_exhausted(request: Request) -> Result:
    """週次枠が上限にあればリセット権を1回使い、取り直した利用枠で回復を確かめる。  pyfltr: allow-comment

    通信の失敗と不正な応答は回復を確かめられない結果として返し、呼出元は今の停止へ進む。
    """
    try:
        auth = await _rpc(request, "account/read", {"refreshToken": False})
        account = auth.get("account")
        if not isinstance(account, dict) or account.get("type") != "chatgpt":
            return Result(False, diagnostic="ChatGPTアカウントではないため自動リセットを見送った")
        identity = usage_refresh.codex_account(auth)
        if identity.startswith("unknown:"):
            return Result(False, diagnostic="アカウントを識別できないため自動リセットを見送った")
        raw = await _rpc(request, "account/rateLimits/read", {})
        reached, selected = _weekly_reached(raw)
        if selected.window is None:
            return Result(False, diagnostic=f"週次枠を確認できないため自動リセットを見送った: {selected.diagnostic}")
        if not reached:
            usable = _usable(raw, selected)
            return Result(
                usable, diagnostic="取り直した週次枠は上限に届いていない" + ("" if usable else "が、通常の利用を拒まれている")
            )
        available, credit_id = _available_credit(selected)
        if not available:
            return Result(False, diagnostic="利用できるリセット権が無い")
        params: dict[str, Any] = {"idempotencyKey": idempotency_key(identity, selected.window.resetsAt)}
        if credit_id is not None:
            params["creditId"] = credit_id
        response = await _rpc(request, "account/rateLimitResetCredit/consume", params)
        outcome = response.get("outcome")
        if outcome not in ("reset", "alreadyRedeemed", "nothingToReset", "noCredit"):
            return Result(False, diagnostic=f"リセット権の消費の応答を解釈できない: {outcome!r}")
        raw = await _rpc(request, "account/rateLimits/read", {})
        await _record(auth, raw)
        recovered = _usable(raw, codex_weekly.select_weekly(raw))
        _LOG.info("Codexの自動リセット: outcome=%s recovered=%s", outcome, recovered)
        return Result(recovered, outcome, "" if recovered else "リセット後の週次枠の回復を確認できない")
    except (OSError, RuntimeError, ValueError, TimeoutError) as error:
        return Result(False, diagnostic=f"自動リセットを確認できない: {type(error).__name__}: {error}")


async def reset_with_client(client: Any) -> Result:
    """App Serverの接続で消費まで行う。照会の後にアカウントが替わったら消費を送らない。  pyfltr: allow-comment"""
    generation = getattr(client, "quota_generation", None)
    request_reset = getattr(client, "request_reset", None)

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "account/rateLimitResetCredit/consume" and request_reset is not None and generation is not None:
            return await request_reset(method, params, generation=generation)
        return await client.request(method, params)

    return await reset_if_exhausted(request)
