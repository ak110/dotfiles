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
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._atk import config_resolution, usage_refresh
from agent_toolkit._common import codex_usage_limit, codex_weekly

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


def enabled_for(identity: str) -> bool:
    return config_resolution.codex_auto_reset_enabled_for(identity)


def idempotency_key(account: str, resets_at: int) -> str:
    return str(uuid.uuid5(_KEY_NAMESPACE, f"{account}:{resets_at}"))


def _weekly_reached(raw: dict[str, Any]) -> tuple[bool, codex_weekly.Weekly]:
    selected = codex_weekly.select_weekly(raw)
    return selected.window is not None and selected.window.usedPercent >= 100, selected


def _usable(raw: dict[str, Any], selected: codex_weekly.Weekly) -> bool:
    """週次枠と、同じ利用枠の他の窓（5時間枠）がどれも上限未満で、通常の利用を拒まれていない。  pyfltr: allow-comment"""
    by_id = raw.get("rateLimitsByLimitId")
    bucket = by_id.get("codex") if isinstance(by_id, dict) else raw.get("rateLimits")
    others = (bucket.get(name) for name in ("primary", "secondary")) if isinstance(bucket, dict) else ()
    return (
        selected.window is not None
        and selected.window.usedPercent < 100
        and raw.get("ordinaryUsageAllowed") is not False
        and not any(isinstance(window, dict) and (codex_usage_limit.used_percent(window) or 0) >= 100 for window in others)
    )


def _available_credit(selected: codex_weekly.Weekly) -> tuple[int, str | None]:
    credits = selected.reset_credits or {}
    count = credits.get("availableCount")
    available = count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 0
    items = credits.get("credits")
    if items is None:
        return available, None
    if not isinstance(items, list):
        return 0, None
    candidates = []
    now = time.time()
    for item in items:
        if not isinstance(item, dict) or item.get("status") != "available" or item.get("resetType") != "codexRateLimits":
            continue
        identifier = item.get("id")
        if not isinstance(identifier, str) or not identifier:
            continue
        expiry = item.get("expiresAt")
        if expiry is None:
            candidates.append((math.inf, identifier))
        elif type(expiry) in (int, float) and now < expiry < math.inf:
            candidates.append((expiry, identifier))
    if not candidates:
        return 0, None
    return available, min(candidates)[1]


def _planned(identity: str, selected: codex_weekly.Weekly, credit_id: str | None) -> bool:
    from agent_toolkit._atk import usage_control

    saved = usage_control.local_store().snapshot().current
    review = saved.decision.reset_review if saved is not None and saved.decision.next_review_at > time.time() else None
    # 使用の根拠はユーザーの許可で、判断が同じアカウントへ別の計画を示した時だけ止める。  pyfltr: allow-comment
    if review is None or review.account != identity:
        return True
    if (
        selected.window is None
        or review.right != credit_id
        or time.time() >= review.expires_at
        or selected.window_id not in review.targets
        or (selected.window_id, selected.window.resetsAt) not in review.window_ends
    ):
        return False
    return any(
        isinstance(item, dict)
        and item.get("id") == credit_id
        and type(item.get("expiresAt")) in (int, float)
        and time.time() < item["expiresAt"] <= review.expires_at
        for item in (selected.reset_credits or {}).get("credits") or ()
    )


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


async def reset_if_exhausted(request: Request, *, verify_permission: bool = False, guarded: bool = False) -> Result:
    """週次枠が上限にあればリセット権を1回使い、取り直した利用枠で回復を確かめる。  pyfltr: allow-comment

    通信の失敗と不正な応答は回復を確かめられない結果として返し、呼出元は今の停止へ進む。
    """
    try:
        auth = await _rpc(request, "account/read", {"refreshToken": False})
        account = auth.get("account")
        if not isinstance(account, dict) or account.get("type") != "chatgpt":
            return Result(False, diagnostic="ChatGPTアカウントではないため自動リセットを見送った")
        identity = usage_refresh.codex_account(auth)
        if identity == "unknown" or identity.startswith("unknown:") or identity.strip() != identity:
            return Result(False, diagnostic="アカウントを識別できないため自動リセットを見送った")
        raw = await _rpc(request, "account/rateLimits/read", {})
        if raw.get("accountId", identity) != identity:
            return Result(False, diagnostic="アカウントと利用枠が一致しない")
        reached, selected = _weekly_reached(raw)
        if selected.window is None:
            return Result(False, diagnostic=f"週次枠を確認できないため自動リセットを見送った: {selected.diagnostic}")
        if not reached:
            await _record(auth, raw)
            usable = _usable(raw, selected)
            return Result(
                usable, diagnostic="取り直した週次枠は上限に届いていない" + ("" if usable else "が、通常の利用を拒まれている")
            )
        available, credit_id = _available_credit(selected)
        if not available:
            return Result(False, diagnostic="利用できるリセット権が無い")
        if verify_permission:
            from agent_toolkit._atk import usage_control

            current = await run_file_operation(usage_control.local_store().snapshot)
            if current.cutover is not None and (not guarded or raw.get("accountId") != identity):
                return Result(False, diagnostic="リセット対象の接続世代とアカウントを確認できない")
            permitted = await run_file_operation(enabled_for, identity)
            if not permitted or not await run_file_operation(_planned, identity, selected, credit_id):
                return Result(False, diagnostic="リセット権の使用許可または対象の判断を確認できない")
            if _available_credit(selected) != (available, credit_id):
                return Result(False, diagnostic="リセット権の期限または対象が変わった")
        params: dict[str, Any] = {"idempotencyKey": idempotency_key(identity, selected.window.resetsAt)}
        if credit_id is not None:
            params["creditId"] = credit_id
        try:
            response = await _rpc(request, "account/rateLimitResetCredit/consume", params)
        except OSError, RuntimeError, TimeoutError:
            response = {}
        outcome = response.get("outcome")
        if outcome not in ("reset", "alreadyRedeemed", "nothingToReset", "noCredit"):
            outcome = None
        raw = await _rpc(request, "account/rateLimits/read", {})
        if raw.get("accountId", identity) != identity:
            return Result(False, diagnostic="再取得した利用枠のアカウントが異なる")
        refreshed = codex_weekly.select_weekly(raw)
        await _record(auth, raw)
        recovered = _usable(raw, refreshed) and refreshed.window_id == selected.window_id
        if outcome is None:
            recovered = recovered and raw.get("ordinaryUsageAllowed") is True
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
        result = await client.request(method, params)
        if generation is not None and client.quota_generation != generation:
            raise RuntimeError("利用枠の確認中に接続世代が変わった")
        return result

    return await reset_if_exhausted(request, verify_permission=True, guarded=callable(request_reset) and generation is not None)
