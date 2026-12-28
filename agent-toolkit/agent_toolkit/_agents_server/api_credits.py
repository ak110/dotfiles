"""委譲先の使用順が`credits`を先頭に置く設定では、残高不足の間に起動する新しい委譲先が毎回クレジットで失敗し、次の接続へ
の切替と再開の往復を繰り返す。
担当は1件ずつ別のプロセスで動くため、プロセス内の保持だけでは次の担当へ伝わらない。
pyfltr: allow-comment(判断の理由)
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
    observations[key] = observed_at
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


def record_claude_success(source: CreditSource, observed_at: float) -> None:
    try:
        usage_observation.record_credit_success(_key("claude", source), observed_at)
    except (OSError, ValueError, sqlite3.Error) as error:
        logging.getLogger(__name__).warning("クレジットでの応答時刻を保存できません: %s", error)


def _saved(key: str) -> tuple[float | None, float | None]:
    if key == _CLAUDE_UNSCOPED:
        return None, None
    try:
        if key.startswith("claude:"):
            return usage_observation.read_credit_observations(key)
        return usage_observation.read_credit_shortage(key), None
    except (OSError, ValueError, sqlite3.Error) as error:
        logging.getLogger(__name__).warning("クレジットの観測を読めないため、通常の使用順で試します: %s", error)
        return None, None


def _recent(observed_at: float | None, now: float) -> bool:
    return observed_at is not None and 0 <= now - observed_at < CREDIT_SHORTAGE_TTL_SECONDS


def _status(engine: str, credit_file: str | None, now: float) -> tuple[float | None, bool]:
    key = _key(engine, credit_source(credit_file) if engine == "claude" and credit_file else None)
    saved, success = _saved(key)
    shortage = max((stamp for stamp in (_caller_observations().get(key), saved) if stamp is not None), default=None)
    if success is not None and _recent(success, now) and (shortage is None or success > shortage):
        return None, True
    return (shortage if _recent(shortage, now) else None), False


def claude_confirmed(credit_file: str | None) -> bool:
    return _status("claude", credit_file, time.time())[1]


def shortage_since(engine: str, credit_file: str | None, now: float) -> float | None:
    return _status(engine, credit_file, now)[0]


def clear() -> None:
    _caller_observations().clear()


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
    credit_file = guard_credit_file or next(
        (
            path
            for item in items
            if kind_of(item) == "credits" and isinstance(path := getattr(item, "api_env_file", None), str) and path
        ),
        None,
    )
    if shortage_since(engine, credit_file, current) is None:
        return tuple(items)
    return tuple(item for item in items if kind_of(item) != "credits") + tuple(
        item for item in items if kind_of(item) == "credits"
    )
