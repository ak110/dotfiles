from __future__ import annotations

import dataclasses
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from agent_toolkit._agents_server import codex_auto_reset, codex_quota, codex_reset, codex_start, codex_types, resume_waits
from agent_toolkit._agents_server.codex_providers_test import _ResetStartupClient
from agent_toolkit._atk import candidate_exclusions, usage_refresh
from agent_toolkit._common import antigravity_cli, quota_recovery, usage_observation, usage_settings
from agent_toolkit._testing.codex_provider_support import backend_with_client

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "provider_environment")

_WEEK, _SHORT = 604800, 18000
_MODEL = "claude-opus-5-5"
R, N, U = quota_recovery.Answer.RECOVERED, quota_recovery.Answer.EXHAUSTED, quota_recovery.Answer.UNKNOWN


@dataclasses.dataclass(frozen=True)
class _Seen:
    weekly: float | None = 5
    short: float | None = 5
    weekly_only: bool = False
    was_both: bool = False
    short_length: dict[str, int | None] | None = None
    allowed: bool | None = True
    spend_reached: bool = False
    since_refusal: float = 20
    weekly_ends_in: float = 3 * 86400

    def raw(self, now: float) -> dict[str, Any]:
        weekly = {"usedPercent": self.weekly, "windowDurationMins": 10080, "resetsAt": int(now + self.weekly_ends_in)}
        short = {"usedPercent": self.short, "windowDurationMins": 300, "resetsAt": int(now + 3600)}
        first, second = (weekly, None) if self.weekly_only else (short, weekly)
        if self.short_length is not None:
            del short["windowDurationMins"]
            first, second = weekly, short | self.short_length
        raw = {
            "accountId": "current-account",
            "spendControlReached": self.spend_reached,
            "rateLimits": {"limitId": "codex", "planType": "pro", "primary": first, "secondary": second},
        }
        return raw if self.allowed is None else raw | {"ordinaryUsageAllowed": self.allowed}


@dataclasses.dataclass(frozen=True)
class _Case:
    seen: _Seen
    refused_at: float
    now: float

    @property
    def observed_at(self) -> float:
        return self.refused_at + self.seen.since_refusal

    @property
    def origin(self) -> codex_types.QuotaOrigin:
        return {
            "provider": "openai",
            "account": "current-account",
            "contract": "pro",
            "weekly_id": "codex:primary" if self.seen.weekly_only else "codex:secondary",
            "resets_at": self.now + 86400,
            "observed_at": self.refused_at,
        }

    def record_codex(self) -> None:
        if self.seen.was_both:
            before = _Seen(weekly=100).raw(self.now)
            usage_refresh.record_codex(before, account="current-account", contract="pro", observed_at=self.refused_at)
        raw = self.seen.raw(self.now)
        usage_refresh.record_codex(raw, account="current-account", contract="pro", observed_at=self.observed_at)


async def _codex_wait(case: _Case, _tmp_path):
    raw = case.seen.raw(case.now)
    return codex_reset._reread_recovery(raw, case.now)


async def _codex_return_cached(case: _Case, _tmp_path):
    case.record_codex()
    return codex_start._stored_recovery(case.origin, case.now)


async def _codex_return_live(case: _Case, tmp_path):
    class Client(_ResetStartupClient):
        async def request_quota(self, method, params):
            read = await super().request_quota(method, params)
            assert read.completed is not None
            completed = dataclasses.replace(read.completed, observed_at=case.observed_at)
            result = read.result if method == "account/read" else case.seen.raw(case.now)
            return codex_quota.Read(result, read.started, completed)

    with pytest.MonkeyPatch.context() as patch:
        async with backend_with_client(patch, Client("live")) as backend:
            return await backend.recovered_quota(case.origin, str(tmp_path), "delegate", "execute")


async def _codex_exclusion(case: _Case, _tmp_path):
    case.record_codex()
    return candidate_exclusions.observed_recovery("codex", None, case.refused_at, case.now)


async def _codex_after_reset(case: _Case, _tmp_path):
    return codex_auto_reset._reread_recovery(case.seen.raw(case.now))


async def _claude(case: _Case, _tmp_path):
    seen = case.seen
    rows = [("seven_day", seen.weekly, seen.weekly_ends_in)]
    if not seen.weekly_only:
        rows.append(("five_hour", seen.short, 3600))
    usage_settings.record_metadata("claude", {"account": "fixture", "contract": "max"})
    usage_observation.observe(
        [
            usage_observation.QuotaWindow("claude", "fixture", kind, used, case.now + ends_in, case.observed_at, contract="max")
            for kind, used, ends_in in rows
        ]
    )
    return resume_waits.usage_recovery(None, case.refused_at)


async def _antigravity(case: _Case, _tmp_path):
    seen = case.seen
    rows = [("3p-weekly", seen.weekly, seen.weekly_ends_in, _WEEK)]
    if not seen.weekly_only:
        rows.append(("3p-5h", seen.short, 3600, _SHORT))
    account = antigravity_cli.USAGE_ACCOUNT
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "agy", account, name, used, case.now + ends_in, case.observed_at, duration_seconds=length, group=_MODEL
            )
            for name, used, ends_in, length in rows
        ]
    )
    return candidate_exclusions.observed_recovery("agy", _MODEL, case.refused_at, case.now)


ENTRIES: dict[str, Callable[[_Case, Any], Awaitable[Any]]] = {
    "codex-wait": _codex_wait,
    "codex-return-cached": _codex_return_cached,
    "codex-return-live": _codex_return_live,
    "codex-exclusion": _codex_exclusion,
    "codex-after-reset": _codex_after_reset,
    "claude": _claude,
    "agy": _antigravity,
}
_CODEX = tuple(name for name in ENTRIES if name.startswith("codex"))
_REREAD = ("codex-wait", "codex-after-reset")
"""拒否の後に取り直した応答だけを渡すため、拒否より前の観測を受け取らない。 pyfltr: allow-comment(判断の理由)"""
_BY_USAGE_ONLY = {"codex-exclusion": R, "claude": R, "agy": R}
"""長さを使わないか、観測が長さを持つ製品である。 pyfltr: allow-comment(判断の理由)"""

CASES: dict[str, tuple[_Seen, Any, dict[str, Any]]] = {
    "recovered": (_Seen(), R, {}),
    "weekly-window-only": (_Seen(weekly_only=True), R, {}),
    "became-weekly-only": (_Seen(weekly_only=True, was_both=True), R, {"codex-return-cached": U}),
    "permission-missing": (_Seen(allowed=None), R, {}),
    "permission-denied": (_Seen(allowed=False), N, {"claude": R, "agy": R}),
    "spend-control-reached": (_Seen(spend_reached=True), R, {}),
    "late-99-percent": (_Seen(weekly=99), R, {"claude": N}),
    "still-exhausted": (_Seen(weekly=100), N, {}),
    "short-window-exhausted": (_Seen(short=100), N, {}),
    "usage-missing": (_Seen(weekly=None), U, {}),
    "short-usage-missing": (_Seen(short=None), U, {"claude": R}),
    "short-length-null": (_Seen(short_length={"windowDurationMins": None}), U, _BY_USAGE_ONLY),
    "short-length-missing": (_Seen(short_length={}), U, _BY_USAGE_ONLY),
    "seen-before-refusal": (_Seen(since_refusal=-10), U, dict.fromkeys(_REREAD, R)),
    "weekly-window-ended": (_Seen(weekly_ends_in=-60), R, dict.fromkeys(_CODEX[:3], U)),
    "exhausted-window-ended": (
        _Seen(weekly=100, weekly_ends_in=-60),
        N,
        {**dict.fromkeys(_CODEX[:3], U), "codex-exclusion": R, "agy": R},
    ),
}


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("name", CASES)
@pytest.mark.asyncio
async def test_every_entry_gives_the_same_answer_for_the_same_observation(name: str, entry: str, tmp_path) -> None:
    seen, expected, differs = CASES[name]
    # 前処理が今の時刻で保存した枠より、新しい観測にする。 pyfltr: allow-comment(判断の理由)
    now = time.time() + 60
    answer = await ENTRIES[entry](_Case(seen, now - 30, now), tmp_path)
    wanted = differs.get(entry, expected)
    if isinstance(answer, bool):
        assert answer is (wanted is R)
    else:
        assert answer.answer is wanted
