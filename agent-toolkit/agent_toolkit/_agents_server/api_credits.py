"""APIクレジットの残高不足の観測を、一定時間だけエンジン別に共有する。  pyfltr: allow-comment

委譲先の使用順が`credits`を先頭に置く設定では、残高不足の間に起動する新しい委譲先が毎回クレジットで失敗し、
次の接続への切替と再開の往復を繰り返す。残高不足を観測した時刻を会話とエンジンごとに非永続で保持し、
`CREDIT_SHORTAGE_TTL_SECONDS`以内に起動する委譲先では`credits`の候補を後ろへ回す（候補からは外さない）。
他の会話の観測も同じ期限で使う。Claudeのクレジット設定（`api_env_file`の参照を解決した値の要約）が分かる場合は、
同じ会話でも設定が一致する観測だけを使う。設定を特定できない観測には会話内の保持を使う。
Codexはクレジット設定の同一性を持たないため、管理サービスのプロセス内でエンジン単位に共有する。

APIクレジットは外部から回復するため、接続順の判定には永続化した状態を使わない。
表示用に、最後に観測した壁時計の時刻だけを利用枠の観測DBへ保存する。
期限を過ぎるか管理サービスのプロセスが終わった後は、通常の使用順で`credits`を再び試す。
会話の管理状態を回収しても、期限内の観測は同じ会話IDの次の会話へ引き継ぐ（`service_context.py`）。
共有管理を使わない単体backendでは、既存のプロセス内の保持を使う。
利用上限など残高不足以外の理由の失敗は対象にしない。
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Callable, Mapping, Sequence

from agent_toolkit._common import env_values, quota_failure, runtime_environment, usage_observation
from agent_toolkit._common.usage_observation import CREDIT_SHORTAGE_TTL_SECONDS as CREDIT_SHORTAGE_TTL_SECONDS

_CREDIT_SHORTAGE_MARKERS = quota_failure.CREDIT_SHORTAGE_MARKERS
"""Claude APIの残高不足を示すエラーの文言（小文字）。利用上限の文言は含めない。"""

_CLAUDE_UNSCOPED_OBSERVATION = "claude:unscoped"

_observations: dict[str, float] = {}
"""エンジン名ごとにプロセス内でだけ保持する観測時刻（`time.monotonic()`の値）。"""
type CreditSource = str
_SOURCE_KEY = secrets.token_bytes(32)
"""クレジット設定の値の要約に使うプロセス内の鍵。要約から資格情報を推測できないようにする。  pyfltr: allow-comment"""
_guard_observations: dict[CreditSource, float] = {}
"""Claudeのクレジット設定ごとに、会話をまたいで共有する観測時刻。  pyfltr: allow-comment"""
_shared_observations: dict[str, float] = {}
"""クレジット設定の同一性を持たないエンジン（Codex）の、会話をまたいで共有する観測時刻。  pyfltr: allow-comment"""


def credit_source(api_env_file: str) -> CreditSource | None:
    try:
        values = env_values.read(api_env_file)
    except OSError, ValueError, TypeError:
        return None
    if not values:
        return None
    payload = json.dumps(sorted(values.items()), ensure_ascii=False).encode()
    return hmac.new(_SOURCE_KEY, payload, hashlib.sha256).hexdigest()


def is_credit_shortage(text: str) -> bool:
    """Claude APIのエラーの本文が残高不足を示すかを返す。"""
    folded = text.casefold()
    return any(marker in folded for marker in _CREDIT_SHORTAGE_MARKERS)


def _caller_observations() -> dict[str, float]:
    caller = runtime_environment.current()
    return _observations if caller is None else caller.credit_shortages


def record_shortage(engine: str, *, now: float | None = None, source: CreditSource | None = None) -> None:
    observations = _caller_observations()
    observed_at = time.monotonic() if now is None else now
    observations[engine] = observed_at
    if engine != "claude":
        _shared_observations[engine] = observed_at
    elif source is None:
        observations[_CLAUDE_UNSCOPED_OBSERVATION] = observed_at
    else:
        observations.pop(_CLAUDE_UNSCOPED_OBSERVATION, None)
        for expired in [
            key for key, stamp in _guard_observations.items() if observed_at - stamp >= CREDIT_SHORTAGE_TTL_SECONDS
        ]:
            del _guard_observations[expired]
        _guard_observations[source] = observed_at

    stamp = time.time()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _save_shortage(engine, stamp)
    else:
        loop.run_in_executor(None, contextvars.copy_context().run, _save_shortage, engine, stamp)


def _save_shortage(engine: str, stamp: float) -> None:
    try:
        usage_observation.record_credit_shortage(engine, stamp)
    except (OSError, ValueError) as error:
        logging.getLogger(__name__).warning("表示用のクレジット残高不足の時刻を保存できません: %s", error)


def merge_caller_observations(source: Mapping[str, float]) -> None:
    caller = runtime_environment.current()
    if caller is None:
        return
    local = caller.credit_shortages
    local_claude = local.get("claude")
    incoming_claude = source.get("claude")
    if incoming_claude is not None and (local_claude is None or incoming_claude >= local_claude):
        incoming_unscoped = source.get(_CLAUDE_UNSCOPED_OBSERVATION) == incoming_claude
        local_unscoped = local.get(_CLAUDE_UNSCOPED_OBSERVATION) == local_claude
        if incoming_unscoped and (incoming_claude != local_claude or local_unscoped):
            local[_CLAUDE_UNSCOPED_OBSERVATION] = incoming_claude
        else:
            local.pop(_CLAUDE_UNSCOPED_OBSERVATION, None)
    for engine, observed_at in source.items():
        if engine != _CLAUDE_UNSCOPED_OBSERVATION and (engine not in local or observed_at > local[engine]):
            local[engine] = observed_at


def clear() -> None:
    caller = runtime_environment.current()
    (_observations if caller is None else caller.credit_shortages).clear()
    if caller is None:
        _guard_observations.clear()
        _shared_observations.clear()


def shortage_active(engine: str, *, now: float | None = None) -> bool:
    """エンジンの残高不足の観測から`CREDIT_SHORTAGE_TTL_SECONDS`未満であるかを返す。"""
    observed_at = _caller_observations().get(engine)
    if observed_at is None:
        return False
    current = time.monotonic() if now is None else now
    return current - observed_at < CREDIT_SHORTAGE_TTL_SECONDS


def order[Item](
    items: Sequence[Item],
    kind_of: Callable[[Item], str],
    *,
    engine: str,
    now: float | None = None,
    guard_credit_file: str | None = None,
) -> tuple[Item, ...]:
    current = time.monotonic() if now is None else now
    observed_at = _shared_observations.get(engine)
    source = None
    if engine == "claude":
        credit_file = guard_credit_file or next(
            (
                path
                for item in items
                if kind_of(item) == "credits" and isinstance(path := getattr(item, "api_env_file", None), str) and path
            ),
            None,
        )
        source = credit_source(credit_file) if credit_file else None
        observed_at = _guard_observations.get(source) if source is not None else None
    local_shortage = shortage_active(engine, now=current)
    if local_shortage and engine == "claude":
        observations = _caller_observations()
        local_shortage = source is None and observations.get(_CLAUDE_UNSCOPED_OBSERVATION) == observations.get(engine)
    if not local_shortage and not (observed_at is not None and 0 <= current - observed_at < CREDIT_SHORTAGE_TTL_SECONDS):
        return tuple(items)
    return tuple(item for item in items if kind_of(item) != "credits") + tuple(
        item for item in items if kind_of(item) == "credits"
    )
