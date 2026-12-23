"""APIクレジットの残高不足の観測を、一定時間だけエンジン別に共有する。  pyfltr: allow-comment

委譲先の使用順が`credits`を先頭に置く設定では、残高不足の間に起動する新しい委譲先が毎回クレジットで失敗し、
次の接続への切替と再開の往復を繰り返す。残高不足を観測した時刻を利用枠の観測DBへ保存し、
`CREDIT_SHORTAGE_TTL_SECONDS`以内に起動する委譲先では、どの会話の観測でも`credits`の候補を後ろへ回す（候補からは外さない）。
担当は1件ずつ別のプロセスで動くため、プロセス内の保持だけでは次の担当へ伝わらない。
Claudeは、クレジット設定（`api_env_file`の参照を解決した値の要約）が一致する観測だけを使う。
設定を特定できない観測は、観測した会話の中でだけ使う。
Codexはクレジット設定の同一性を持たないため、エンジン単位に使う。

APIクレジットは外部から回復するため、期限を過ぎれば通常の使用順で`credits`を再び試す。
利用上限など残高不足以外の理由の失敗は対象にしない。
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Sequence

from agent_toolkit._common import env_values, quota_failure, runtime_environment, usage_observation
from agent_toolkit._common.usage_observation import CREDIT_SHORTAGE_TTL_SECONDS as CREDIT_SHORTAGE_TTL_SECONDS

_CREDIT_SHORTAGE_MARKERS = quota_failure.CREDIT_SHORTAGE_MARKERS
"""Claude APIの残高不足を示すエラーの文言（小文字）。利用上限の文言は含めない。"""

_CLAUDE_UNSCOPED = "claude:unscoped"

_observations: dict[str, float] = {}
type CreditSource = str


def credit_source(api_env_file: str) -> CreditSource | None:
    try:
        values = env_values.read(api_env_file)
    except OSError, ValueError, TypeError:
        return None
    if not values:
        return None
    payload = json.dumps(sorted(values.items()), ensure_ascii=False).encode()
    return hashlib.sha256(payload).hexdigest()


def is_credit_shortage(text: str) -> bool:
    """Claude APIのエラーの本文が残高不足を示すかを返す。"""
    folded = text.casefold()
    return any(marker in folded for marker in _CREDIT_SHORTAGE_MARKERS)


def _caller_observations() -> dict[str, float]:
    caller = runtime_environment.current()
    return _observations if caller is None else caller.credit_shortages


def _key(engine: str, source: CreditSource | None) -> str:
    if engine != "claude":
        return engine
    return _CLAUDE_UNSCOPED if source is None else f"claude:{source}"


def record_shortage(engine: str, *, now: float | None = None, source: CreditSource | None = None) -> None:
    observations = _caller_observations()
    observed_at = time.time() if now is None else now
    key = _key(engine, source)
    observations[engine] = observations[key] = observed_at
    names = {engine} if key == _CLAUDE_UNSCOPED else {engine, key}
    if key != _CLAUDE_UNSCOPED:
        observations.pop(_CLAUDE_UNSCOPED, None)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _save_shortage(names, observed_at)
    else:
        loop.run_in_executor(None, contextvars.copy_context().run, _save_shortage, names, observed_at)


def _save_shortage(names: set[str], observed_at: float) -> None:
    try:
        for name in sorted(names):
            usage_observation.record_credit_shortage(name, observed_at)
    except (OSError, ValueError, sqlite3.Error) as error:
        logging.getLogger(__name__).warning("クレジット残高不足の時刻を保存できません: %s", error)


def _saved_shortage(key: str) -> float | None:
    if key == _CLAUDE_UNSCOPED:
        return None
    try:
        return usage_observation.read_credit_shortage(key)
    except (OSError, ValueError, sqlite3.Error) as error:
        logging.getLogger(__name__).warning("クレジット残高不足の時刻を読めないため、通常の使用順で試します: %s", error)
        return None


def _recent(observed_at: float | None, now: float) -> bool:
    return observed_at is not None and 0 <= now - observed_at < CREDIT_SHORTAGE_TTL_SECONDS


def clear() -> None:
    _caller_observations().clear()


def shortage_active(engine: str, *, now: float | None = None) -> bool:
    return _recent(_caller_observations().get(engine), time.time() if now is None else now)


def order[Item](
    items: Sequence[Item],
    kind_of: Callable[[Item], str],
    *,
    engine: str,
    now: float | None = None,
    guard_credit_file: str | None = None,
) -> tuple[Item, ...]:
    if not any(kind_of(item) == "credits" for item in items):
        return tuple(items)
    current = time.time() if now is None else now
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
    key = _key(engine, source)
    if not _recent(_caller_observations().get(key), current) and not _recent(_saved_shortage(key), current):
        return tuple(items)
    return tuple(item for item in items if kind_of(item) != "credits") + tuple(
        item for item in items if kind_of(item) == "credits"
    )
