"""サブスクリプションの起動前に、同梱分の枯渇後の支払い方を確認する。  pyfltr: allow-comment"""

import asyncio
import re
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

from agent_toolkit._atk import claude_connection, claude_usage_refresh, launch_refresh, usage_refresh
from agent_toolkit._common import codex_models, usage_observation, usage_permissions, usage_settings


def _fresh(profile: Mapping[str, object]) -> bool:
    observed = profile.get("billing_observed_at")
    return (
        isinstance(observed, (int, float))
        and 0 <= time.time() - observed <= usage_observation.FRESH_SECONDS
        and profile.get("billing_account") == profile.get("account")
        and bool(profile.get("billing_account"))
    )


def continuation(engine: str, profile: Mapping[str, object]) -> tuple[usage_permissions.Payment, ...] | None:
    """利用率やリセット権から枯渇時の停止を推測しない。  pyfltr: allow-comment"""
    if not _fresh(profile):
        return None
    if engine == "claude":
        # 追加利用が有効でもAPIの従量接続と同じ財布とは確認できない。  pyfltr: allow-comment
        return () if profile.get("extra_usage_enabled") is False else None
    limit = profile.get("individual_limit")
    if isinstance(limit, dict):
        amount = limit.get("limit")
        reset = limit.get("resetsAt")
        if (
            limit.get("unit", "credit") == "credit"
            and isinstance(amount, str)
            and re.fullmatch(r"0(?:[.]0+)?", amount)
            and type(reset) is int
            and reset > time.time()
        ):
            return ()
    credits = profile.get("credits")
    if isinstance(credits, dict) and credits.get("unlimited") is False:
        if credits.get("hasCredits") is True:
            return (usage_permissions.Payment.CREDITS,)
        balance = credits.get("balance")
        if balance is None:
            # 残高を欠いた応答では、同じアカウントで課金の状態が続く間に確かめた残高を使う。  pyfltr: allow-comment
            balance = profile.get("balance_confirmed")
        if (
            engine == "codex"
            and credits.get("hasCredits") is False
            and isinstance(balance, str)
            and re.fullmatch(r"0(?:[.]0+)?", balance)
            and profile.get("ordinaryUsageAllowed") is True
            and profile.get("spendControlReached") is not True
        ):
            return ()
    return None


def _refresh_billing(engine: str) -> None:
    """起動判定に必要な製品だけを読み取る。接続候補の照会へは戻らない。  pyfltr: allow-comment"""

    def fetch() -> None:
        if engine == "claude":
            claude_usage_refresh.refresh_claude(claude_connection.observation_connection(), None, force=True)
        else:
            asyncio.run(codex_models.with_app_server(usage_refresh.read_codex_usage))

    # 上限の再確認からも接続候補を読むため、同じ取得の終了を自分で待たない。  pyfltr: allow-comment
    key = f"billing:{engine}"
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        launch_refresh.refresh_for_launch(key, fetch)
    else:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(launch_refresh.refresh_for_launch, key, fetch).result()


def profile_for_launch(engine: str) -> Mapping[str, object]:
    profile = usage_settings.read_metadata(engine)
    if not _fresh(profile) and not usage_refresh.refresh_disabled():
        _refresh_billing(engine)
        return usage_settings.read_metadata(engine)
    return profile
